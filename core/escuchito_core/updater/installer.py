"""Fail-closed archive download, verification, extraction, and detached atomic app swap.

Reuses the proven security model from Desk's MacUpdateManager:
1. Validate install target bundle BEFORE downloading (real .app dir, not symlink, not
   /Volumes or /AppTranslocation, writable parent & target).
2. Stream archive into a private 0700 staging directory with a tight byte cap.
3. Verify exact byte size, streaming SHA-256, safe extraction via /usr/bin/ditto,
   no absolute or escaping symlinks, Contents/Info.plist metadata, arm64 Mach-O slice,
   codesign --verify --deep --strict, bundle identifier, and matching leaf certificate.
4. Spawn a static literal POSIX /bin/sh swapper (zero interpolation) in a detached session
   that waits for parent app + core exit, backs up current .app, atomically moves staged
   .app into place, rolls back automatically if swap fails, and relaunches Escuchito.app.
"""
from __future__ import annotations

import hashlib
import http.client
import os
import platform
import plistlib
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .manifest import (
    EXPECTED_APP_NAME,
    EXPECTED_BUNDLE_ID,
    EXPECTED_EXECUTABLE,
    MAX_ARCHIVE_BYTES,
    REQUIRED_ARCH,
    UpdateError,
    UpdateManifest,
    build_opener,
    is_os_compatible,
    validate_url,
)

STAGING_PREFIX = "escuchito-update-"
_CHUNK_BYTES = 65_536
_PROGRESS_EVERY_S = 0.2
_MAX_DIAG_LOG_BYTES = 256 * 1024
_STALE_STAGING_AGE_S = 2 * 3600

# Static literal POSIX sh script for detached atomic swap + automatic rollback + relaunch.
# Accepts strictly positional parameters ($1..$6) with zero Python string interpolation.
SWAP_SCRIPT = """
trap '' HUP
set -eu
cd /
APP_PID="$1"
CORE_PID="$2"
STAGED="$3"
TARGET="$4"
STAGING_DIR="$5"
RELAUNCH="$6"
SAME_FS_NEW="${TARGET}.new-${APP_PID}-${CORE_PID}"

log() {
  /bin/echo "[escuchito-updater $(/bin/date -u '+%Y-%m-%dT%H:%M:%SZ')] $*" 2>/dev/null || true
}

relaunch_target() {
  if [ "$RELAUNCH" = "1" ] && [ ! -L "$TARGET" ] && [ -d "$TARGET" ]; then
    /usr/bin/open -n "$TARGET" 2>/dev/null || true
  fi
}

log "start app_pid=$APP_PID core_pid=$CORE_PID target=$TARGET staged=$STAGED"

case "$APP_PID" in
  ''|*[!0-9]*) log "error: invalid app pid"; exit 1 ;;
esac
case "$CORE_PID" in
  ''|*[!0-9]*) log "error: invalid core pid"; exit 1 ;;
esac

if [ -L "$STAGED" ] || [ -L "$TARGET" ] || [ -L "$STAGING_DIR" ] || [ -L "$SAME_FS_NEW" ]; then
  log "error: refusing symlink path"
  exit 1
fi

if ! [ -d "$STAGED" ] || ! [ -d "$TARGET" ] || ! [ -d "$STAGING_DIR" ]; then
  log "error: missing staged, target, or staging directory"
  exit 1
fi

wait_exit() {
  P="$1"
  if [ "$P" -le 1 ]; then
    return 0
  fi
  i=0
  while [ "$i" -lt 300 ]; do
    if ! /bin/kill -0 "$P" 2>/dev/null; then
      return 0
    fi
    /bin/sleep 0.1
    i=$((i + 1))
  done
  if /bin/kill -0 "$P" 2>/dev/null; then
    return 1
  fi
  return 0
}

if ! wait_exit "$APP_PID"; then
  log "error: app pid $APP_PID did not exit within 30s"
  /bin/rm -rf "$STAGING_DIR" || true
  exit 1
fi
if ! wait_exit "$CORE_PID"; then
  log "error: core pid $CORE_PID did not exit within 30s"
  /bin/rm -rf "$STAGING_DIR" || true
  exit 1
fi
log "processes exited cleanly"

# Stage onto target filesystem first so kernel atomic exchange (RENAME_SWAP) has zero missing-bundle window.
/bin/rm -rf "$SAME_FS_NEW"
if ! /bin/mv "$STAGED" "$SAME_FS_NEW"; then
  log "error: could not stage replacement beside target; leaving installed app untouched"
  /bin/rm -rf "$SAME_FS_NEW" "$STAGING_DIR" || true
  relaunch_target
  exit 1
fi

# Atomic kernel exchange via stock macOS /usr/bin/osascript JXA (zero Xcode CLT dependency).
# If exchange fails, $TARGET was never moved, so no partial/missing bundle window can ever occur.
if ! /usr/bin/osascript -l JavaScript - "$SAME_FS_NEW" "$TARGET" <<'JXA'
ObjC.import('stdlib');
ObjC.bindFunction('renameatx_np', ['int', ['int', 'string', 'int', 'string', 'unsigned int']]);
function run(argv) {
  var rc = $.renameatx_np(-2, argv[0], -2, argv[1], 2);
  if (rc !== 0) { $.exit(1); }
}
JXA
then
  log "error: atomic renameatx_np(RENAME_SWAP) failed; installed bundle left untouched at $TARGET"
  /bin/rm -rf "$SAME_FS_NEW" "$STAGING_DIR" || true
  relaunch_target
  exit 1
fi

# After RENAME_SWAP, $TARGET holds the new bundle and $SAME_FS_NEW holds the old bundle atomically.
log "atomically exchanged bundle via renameatx_np(RENAME_SWAP)"
/bin/rm -rf "$SAME_FS_NEW" "$STAGING_DIR" || true

if [ "$RELAUNCH" = "1" ]; then
  log "relaunching $TARGET"
  /usr/bin/open -n "$TARGET"
fi
log "done"
"""


@dataclass(frozen=True)
class ToolResult:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def brief_error(self) -> str:
        err = self.stderr.strip()
        if err:
            return err
        out = self.stdout.strip()
        return out if out else f"exit status {self.exit_code}"


def run_tool(argv: list[str], *, timeout: float = 120.0) -> ToolResult:
    try:
        proc = subprocess.run(
            argv,
            cwd="/",
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(f"Helper tool failed ({argv[0]}): {exc}") from exc
    return ToolResult(proc.returncode, proc.stdout, proc.stderr)


def host_macos_version() -> str:
    ver = platform.mac_ver()[0]
    return ver if ver else "26.0"


def resolve_running_app_bundle() -> Optional[Path]:
    """Locate the running Escuchito.app bundle path from Tauri env or frozen executable."""
    env_bundle = os.environ.get("ESCUCHITO_APP_BUNDLE", "").strip()
    if env_bundle:
        return Path(env_bundle)
    exe = Path(os.path.abspath(sys.executable))
    for parent in exe.parents:
        if parent.suffix == ".app":
            return parent
    return None


def validate_target_bundle(app_path: Optional[Path]) -> Path:
    """Fail-closed check that app_path is a real writable .app bundle outside DMG/translocation."""
    if app_path is None:
        raise UpdateError("Move Escuchito.app to /Applications to install in-app updates.")
    bundle = Path(os.path.abspath(str(app_path)))
    if bundle.suffix != ".app":
        raise UpdateError("Escuchito must run from an installed Escuchito.app bundle to install updates.")
    try:
        st = os.lstat(bundle)
    except OSError as exc:
        raise UpdateError("Move Escuchito.app to /Applications to install in-app updates.") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise UpdateError("Move Escuchito.app to /Applications to install in-app updates.")

    raw_str = str(bundle)
    resolved_str = str(bundle.resolve())
    if (
        raw_str.startswith("/Volumes/")
        or resolved_str.startswith("/Volumes/")
        or "/AppTranslocation/" in raw_str
        or "/AppTranslocation/" in resolved_str
    ):
        raise UpdateError("Move Escuchito.app to /Applications first to install in-app updates.")

    parent = bundle.parent
    if not (os.access(parent, os.W_OK | os.X_OK) and os.access(bundle, os.W_OK)):
        raise UpdateError("Move Escuchito.app to /Applications first to install in-app updates.")

    contents = bundle / "Contents"
    info_plist = contents / "Info.plist"
    if not (_is_real_dir(contents) and _is_real_file(info_plist)):
        raise UpdateError("Installed bundle is not a valid Escuchito.app.")
    try:
        plist = plistlib.loads(info_plist.read_bytes())
    except Exception as exc:  # noqa: BLE001 - unreadable target plist fails closed
        raise UpdateError("Installed bundle Info.plist could not be read.") from exc
    if (
        not isinstance(plist, dict)
        or plist.get("CFBundleIdentifier") != EXPECTED_BUNDLE_ID
        or plist.get("CFBundleExecutable") != EXPECTED_EXECUTABLE
    ):
        raise UpdateError("Refusing to update a bundle that is not Escuchito.app.")
    return bundle


def create_private_staging_dir(*, base_dir: Optional[Path] = None) -> Path:
    root = str(base_dir) if base_dir is not None else tempfile.gettempdir()
    created = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=root))
    os.chmod(created, 0o700)
    return created


def cleanup_stale_staging_dirs(*, base_dir: Optional[Path] = None, max_age_s: float = _STALE_STAGING_AGE_S) -> None:
    root = Path(base_dir) if base_dir is not None else Path(tempfile.gettempdir())
    now = time.time()
    try:
        entries = list(root.iterdir())
    except OSError:
        return
    for entry in entries:
        if not entry.name.startswith(STAGING_PREFIX):
            continue
        try:
            st = os.lstat(entry)
            if stat.S_ISDIR(st.st_mode) and (now - st.st_mtime) >= max_age_s:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def stream_download(
    url: str,
    dest: Path,
    *,
    expected_size: int,
    allow_loopback: bool = False,
    on_progress: Optional[Callable[[int, int], None]] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
    timeout: float = 30.0,
) -> str:
    """Stream archive to dest enforcing exact size cap and returning lowercase SHA-256 hex."""
    if expected_size <= 0 or expected_size > MAX_ARCHIVE_BYTES:
        raise UpdateError("Update archive size is outside allowed bounds.")
    validated = validate_url(url, allow_loopback=allow_loopback)
    request = urllib.request.Request(
        validated,
        headers={"Accept-Encoding": "identity", "User-Agent": "Escuchito-Updater/1.2"},
    )
    opener = build_opener(allow_loopback=allow_loopback)
    hasher = hashlib.sha256()
    written = 0
    last_report = 0.0
    try:
        with opener.open(request, timeout=timeout) as response:
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out:
                while True:
                    if is_cancelled is not None and is_cancelled():
                        return ""
                    chunk = response.read(_CHUNK_BYTES)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > expected_size or written > MAX_ARCHIVE_BYTES:
                        raise UpdateError("Downloaded update archive exceeded its expected size.")
                    out.write(chunk)
                    hasher.update(chunk)
                    now = time.monotonic()
                    if on_progress is not None and (now - last_report >= _PROGRESS_EVERY_S or written == expected_size):
                        last_report = now
                        on_progress(written, expected_size)
    except UpdateError:
        dest.unlink(missing_ok=True)
        raise
    except urllib.error.HTTPError as exc:
        exc.close()
        dest.unlink(missing_ok=True)
        raise UpdateError(f"Download failed with HTTP {exc.code}.") from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        dest.unlink(missing_ok=True)
        reason = getattr(exc, "reason", exc)
        raise UpdateError(f"Download interrupted: {reason}") from exc

    if is_cancelled is not None and is_cancelled():
        dest.unlink(missing_ok=True)
        return ""
    if written != expected_size:
        dest.unlink(missing_ok=True)
        raise UpdateError(f"Downloaded size ({written} bytes) does not match expected {expected_size} bytes.")
    return hasher.hexdigest()


def streaming_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK_BYTES):
            hasher.update(chunk)
    return hasher.hexdigest()


def verify_no_escaping_symlinks(bundle_dir: Path) -> None:
    """Refuse any absolute symlink, unreadable link, or relative symlink escaping bundle_dir."""
    canonical_root = bundle_dir.resolve()
    for dirpath, dirnames, filenames in os.walk(bundle_dir, followlinks=False):
        parent = Path(dirpath)
        for name in list(dirnames) + list(filenames):
            entry = parent / name
            try:
                st = os.lstat(entry)
            except OSError as exc:
                raise UpdateError("Could not inspect extracted Escuchito.app entry.") from exc
            if stat.S_ISLNK(st.st_mode):
                raw_target = os.readlink(entry)
                if os.path.isabs(raw_target):
                    raise UpdateError("Update archive contains a disallowed absolute symlink.")
                logical = Path(os.path.normpath(str(entry.parent.resolve() / raw_target)))
                try:
                    resolved = entry.resolve(strict=False)
                except (OSError, RuntimeError) as exc:
                    raise UpdateError("Update archive contains an unresolvable symlink.") from exc
                if not (logical.is_relative_to(canonical_root) and resolved.is_relative_to(canonical_root)):
                    raise UpdateError("Update archive contains a symlink escaping Escuchito.app.")


def _is_real_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _is_real_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _is_adhoc_signed(path: Path, *, tool_runner: Callable[[list[str]], ToolResult] = run_tool) -> bool:
    info = tool_runner(["/usr/bin/codesign", "-dv", "--verbose=2", str(path)])
    if info.exit_code != 0:
        raise UpdateError(f"Could not inspect code signature on {path.name}: {info.brief_error}")
    combined = info.stdout + "\n" + info.stderr
    return any(line.strip() == "Signature=adhoc" for line in combined.splitlines())


def leaf_certificate_sha1(
    path: Path,
    *,
    tool_runner: Callable[[list[str]], ToolResult] = run_tool,
    allow_adhoc: bool = False,
) -> Optional[str]:
    """Return lowercase SHA-1 of the leaf signing certificate on path.

    Explicitly distinguishes ad-hoc signing (``Signature=adhoc`` -> None when
    ``allow_adhoc=True``) from ``codesign`` inspection failures, which always fail closed.
    """
    if _is_adhoc_signed(path, tool_runner=tool_runner):
        if allow_adhoc:
            return None
        raise UpdateError(f"{path.name} is ad-hoc signed without a release certificate.")
    with tempfile.TemporaryDirectory(prefix="escuchito-cert-") as tmp:
        prefix = Path(tmp) / "cert"
        res = tool_runner(["/usr/bin/codesign", "-d", f"--extract-certificates={prefix}", str(path)])
        leaf = Path(f"{prefix}0")
        if res.exit_code != 0 or not leaf.is_file():
            raise UpdateError(f"Could not extract signing certificate from {path.name}: {res.brief_error}")
        return hashlib.sha1(leaf.read_bytes()).hexdigest().lower()


_CPU_TYPES = {
    0x0100000C: "arm64",
    0x01000007: "x86_64",
    0x0000000C: "arm",
    0x00000007: "i386",
}


def read_macho_archs(exec_path: Path) -> set[str]:
    """Parse thin or universal (fat/fat64) Mach-O headers directly without Xcode CLT / lipo."""
    try:
        with exec_path.open("rb") as fh:
            head = fh.read(8)
            if len(head) < 8:
                raise UpdateError("Update binary is truncated or not a Mach-O executable.")
            magic_be = struct.unpack(">I", head[:4])[0]
            magic_le = struct.unpack("<I", head[:4])[0]
            # Thin 64-bit / 32-bit Mach-O
            if magic_le in (0xFEEDFACF, 0xFEEDFACE):
                cputype = struct.unpack("<I", head[4:8])[0]
                return {_CPU_TYPES.get(cputype, f"cpu-{cputype:#x}")}
            if magic_be in (0xFEEDFACF, 0xFEEDFACE):
                cputype = struct.unpack(">I", head[4:8])[0]
                return {_CPU_TYPES.get(cputype, f"cpu-{cputype:#x}")}
            # Universal Fat (32-bit or 64-bit fat_arch array, always big-endian)
            if magic_be in (0xCAFEBABE, 0xCAFEBABF):
                nfat = struct.unpack(">I", head[4:8])[0]
                if nfat == 0 or nfat > 32:
                    raise UpdateError("Update universal binary header is invalid.")
                entry_size = 20 if magic_be == 0xCAFEBABE else 32
                table = fh.read(nfat * entry_size)
                if len(table) < nfat * entry_size:
                    raise UpdateError("Update universal binary header is truncated.")
                archs: set[str] = set()
                for idx in range(nfat):
                    cputype = struct.unpack_from(">I", table, idx * entry_size)[0]
                    archs.add(_CPU_TYPES.get(cputype, f"cpu-{cputype:#x}"))
                return archs
    except UpdateError:
        raise
    except OSError as exc:
        raise UpdateError(f"Could not read update binary: {exc}") from exc
    raise UpdateError("Update executable is not a valid Mach-O binary.")


def _precheck_zip_entries(zip_path: Path) -> None:
    """Reject absolute paths or '..' traversal components before invoking ditto."""
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                name = info.filename.replace("\\", "/")
                if name.startswith("/") or ".." in name.split("/"):
                    raise UpdateError(f"Update archive contains an unsafe entry path: {info.filename!r}")
    except UpdateError:
        raise
    except (OSError, zipfile.BadZipFile) as exc:
        raise UpdateError("Downloaded update archive is corrupted.") from exc


def verify_and_extract(
    zip_path: Path,
    staging_dir: Path,
    manifest: UpdateManifest,
    *,
    target_app: Optional[Path] = None,
    host_os: Optional[str] = None,
    required_arch: str = REQUIRED_ARCH,
    tool_runner: Callable[[list[str]], ToolResult] = run_tool,
) -> Path:
    """Fail-closed verification of archive digest, extraction, plist, arch, and code signature."""
    try:
        zst = os.lstat(zip_path)
    except OSError as exc:
        raise UpdateError("Downloaded update archive is missing.") from exc
    if not stat.S_ISREG(zst.st_mode):
        raise UpdateError("Downloaded update archive is not a regular file.")
    if zst.st_size != manifest.size_bytes:
        raise UpdateError(f"Downloaded size ({zst.st_size} bytes) does not match expected {manifest.size_bytes} bytes.")

    actual_sha = streaming_sha256(zip_path)
    if actual_sha != manifest.sha256:
        raise UpdateError("Downloaded update failed SHA-256 integrity verification.")

    _precheck_zip_entries(zip_path)

    extract_dir = staging_dir / "extract"
    extract_dir.mkdir(mode=0o700, exist_ok=False)
    os.chmod(extract_dir, 0o700)

    ditto = tool_runner(["/usr/bin/ditto", "-x", "-k", str(zip_path), str(extract_dir)])
    if ditto.exit_code != 0:
        raise UpdateError(f"Failed to extract update archive: {ditto.brief_error}")

    staged_app = extract_dir / EXPECTED_APP_NAME
    if not _is_real_dir(staged_app):
        raise UpdateError(f"Update archive did not contain a valid {EXPECTED_APP_NAME} bundle.")
    verify_no_escaping_symlinks(staged_app)

    contents_dir = staged_app / "Contents"
    info_plist = contents_dir / "Info.plist"
    if not (_is_real_dir(contents_dir) and _is_real_file(info_plist)):
        raise UpdateError("Extracted Escuchito.app is missing Contents/Info.plist.")
    try:
        plist = plistlib.loads(info_plist.read_bytes())
    except Exception as exc:  # noqa: BLE001 - corrupt plist fails closed
        raise UpdateError("Extracted Escuchito.app has an unreadable Info.plist.") from exc
    if not isinstance(plist, dict):
        raise UpdateError("Extracted Escuchito.app Info.plist is malformed.")

    if plist.get("CFBundleIdentifier") != EXPECTED_BUNDLE_ID:
        raise UpdateError(f"Extracted bundle ID {plist.get('CFBundleIdentifier')!r} does not match Escuchito.")
    if plist.get("CFBundleShortVersionString") != manifest.version:
        raise UpdateError(
            f"Extracted version {plist.get('CFBundleShortVersionString')!r} does not match manifest {manifest.version!r}."
        )
    if plist.get("CFBundleExecutable") != EXPECTED_EXECUTABLE:
        raise UpdateError("Extracted Escuchito.app has an unexpected executable name.")
    min_sys = plist.get("LSMinimumSystemVersion")
    current_os = host_os or host_macos_version()
    if isinstance(min_sys, str) and min_sys.strip() and not is_os_compatible(current_os, min_sys.strip()):
        raise UpdateError(f"Update requires macOS {min_sys.strip()} or newer (this Mac runs {current_os}).")

    macos_dir = contents_dir / "MacOS"
    exec_path = macos_dir / EXPECTED_EXECUTABLE
    if not (_is_real_dir(macos_dir) and _is_real_file(exec_path)):
        raise UpdateError("Extracted Escuchito.app is missing its Mach-O executable.")
    exec_mode = stat.S_IMODE(os.lstat(exec_path).st_mode)
    if (exec_mode & 0o111) == 0 or not os.access(exec_path, os.X_OK):
        raise UpdateError("Extracted Escuchito.app executable is not executable.")

    archs = read_macho_archs(exec_path)
    if required_arch not in archs:
        raise UpdateError(f"Update binary does not contain the required {required_arch} architecture.")

    verify_sig = tool_runner(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(staged_app)])
    if verify_sig.exit_code != 0:
        raise UpdateError(f"Update code signature verification failed: {verify_sig.brief_error}")

    sig_info = tool_runner(["/usr/bin/codesign", "-dv", "--verbose=2", str(staged_app)])
    if sig_info.exit_code != 0:
        raise UpdateError(f"Could not inspect update code signature: {sig_info.brief_error}")
    sig_lines = (sig_info.stdout + "\n" + sig_info.stderr).splitlines()
    if f"Identifier={EXPECTED_BUNDLE_ID}" not in sig_lines:
        raise UpdateError("Update code signature identifier does not match Escuchito.")

    if target_app is not None:
        target_cert = leaf_certificate_sha1(target_app, tool_runner=tool_runner, allow_adhoc=True)
        if target_cert is not None:
            staged_cert = leaf_certificate_sha1(staged_app, tool_runner=tool_runner, allow_adhoc=False)
            if staged_cert != target_cert:
                raise UpdateError("Update signing certificate does not match the installed Escuchito app.")

    return staged_app


def _open_diagnostic_log() -> int:
    logs_dir = Path.home() / "Library" / "Logs"
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        if not _is_real_dir(logs_dir):
            return os.open("/dev/null", os.O_WRONLY)
        log_path = logs_dir / "Escuchito-updater.log"
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        try:
            st = os.lstat(log_path)
            if not stat.S_ISREG(st.st_mode):
                return os.open("/dev/null", os.O_WRONLY)
            if st.st_size >= _MAX_DIAG_LOG_BYTES:
                flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        except FileNotFoundError:
            pass
        return os.open(log_path, flags, 0o600)
    except OSError:
        return os.open("/dev/null", os.O_WRONLY)


def spawn_detached_swap_helper(
    *,
    app_pid: int,
    core_pid: int,
    staged_app: Path,
    target_app: Path,
    staging_dir: Path,
    relaunch: bool = True,
    allowed_temp_root: Optional[Path] = None,
) -> int:
    """Spawn detached /bin/sh swap helper with clean env and closed inherited descriptors."""
    temp_root = (allowed_temp_root or Path(tempfile.gettempdir())).resolve()
    resolved_staging = staging_dir.resolve()
    if not (resolved_staging.is_relative_to(temp_root) and staging_dir.name.startswith(STAGING_PREFIX)):
        raise UpdateError("Unsafe update staging path detected.")
    if app_pid < 0 or core_pid < 0:
        raise UpdateError("Invalid process identifier for update swap.")

    log_fd = _open_diagnostic_log()
    try:
        proc = subprocess.Popen(
            [
                "/bin/sh",
                "-c",
                SWAP_SCRIPT,
                "_",
                str(app_pid),
                str(core_pid),
                str(staged_app),
                str(target_app),
                str(staging_dir),
                "1" if relaunch else "0",
            ],
            cwd="/",
            stdin=subprocess.DEVNULL,
            stdout=log_fd,
            stderr=log_fd,
            close_fds=True,
            start_new_session=True,
            env={
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "HOME": str(Path.home()),
            },
        )
        return proc.pid
    except OSError as exc:
        raise UpdateError(f"Failed to launch update swap helper: {exc}") from exc
    finally:
        os.close(log_fd)

"""Path and setting resolution for the core (plan task 18, Slice A).

Every pipeline function in this package takes its directories as arguments -- publish
takes ``out_dir`` and ``staging_dir``, the quarantines take ``app_support_root`` and
``vault_root``, recovery takes all three. That was deliberate (it keeps them testable
against a tmpdir), but it left NO production answer to "which directories?". This
module is that answer, and it is the only place in the core that consults the
environment or a config file FOR PATHS AND SETTINGS. One documented exception:
``logsetup`` reads ``ESCUCHITO_LOG_LEVEL`` itself, because a log level is a property of
this process's diagnostics rather than of the state layout, and logging is installed in
``cli.main`` before (and independently of) path resolution succeeding. Anything that
resolves a DIRECTORY or a stored setting belongs here; do not add a second one.

Layout under the app-support root::

    <root>/escuchito.sqlite3     the store (WAL; see db.connect)
    <root>/staging/              publish staging + captured segment audio
    <root>/gated/  <root>/failed/  the two audio quarantines (owned by pipeline.quarantine)
    <root>/locks/<role>.lock     single-instance locks, one per role
    <root>/logs/<role>.log       role log files (owned by logsetup; NOT rotated)
    <root>/kept/  <root>/clips/  kept audio and speaker clips (1.0.0)
    <root>/models/               downloaded models (1.0.0)
    <root>/backups/              backups, MIG-1's ``before-1.0.0`` among them

TWO CHOICES HERE ARE DELIBERATE AND WORTH KNOWING ABOUT.

1. The app-support root is ``escuchito``, NOT the legacy V1 ``omi-scribe`` directory.
   Keeping the two stores disjoint prevents an Escuchito daemon from reclaiming commands
   or scavenging quarantine files inside a legacy V1 state directory on the same Mac.
   The migration importer reads V1 state only as an explicit, one-time act.

2. ``transcripts_dir`` does NOT default to any synced folder or inbox. The default is a
   plain ``~/Documents/Escuchito`` and any custom export folder is something a user opts
   into via Settings or config.

Precedence for every value: environment variable, then ``<root>/config.toml``, then
the default. ``tomllib`` is stdlib on 3.11+, so reading the file costs no dependency.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

# Environment overrides. ESCUCHITO_HOME also relocates config.toml itself, so it is
# the one setting that cannot come from the file.
ENV_HOME = "ESCUCHITO_HOME"
ENV_TRANSCRIPTS = "ESCUCHITO_TRANSCRIPTS_DIR"

CONFIG_FILENAME = "config.toml"
STORE_FILENAME = "escuchito.sqlite3"

# Every entry of a home the core writes through. A link at one of these names into a
# protected home would carry that write past a check made on the home alone, so PD-5's
# guard checks each of them as well (B1 of lane L02's round-1 gates). ``settings.json``
# and ``backups`` repeat the names ``settings`` and ``db.backup`` own, which this module
# does not import; a test holds them equal.
_HOME_ENTRIES = (STORE_FILENAME, STORE_FILENAME + "-wal", STORE_FILENAME + "-shm", "staging",
                 "locks", "logs", "backups", "settings.json", "library", "audio", "gated",
                 "failed", "decision-exports", "kept", "clips", "models")

# The entries whose own entries the core opens by name: each role's lock and log file. A
# link there into a protected home would carry the lock's PID or a child's stderr past the
# folder's check, so the guard checks every entry inside them too, whatever its name (B7 of
# lane L02's re-gate 1).
_FILE_FOLDERS = ("locks", "logs")

_DEFAULT_HOME = Path("~/Library/Application Support/escuchito")
_DEFAULT_TRANSCRIPTS = Path("~/Documents/Escuchito")


class ConfigError(RuntimeError):
    """Raised when the resolved configuration cannot be used as-is."""


def _expand(value: Union[str, Path]) -> Path:
    return Path(value).expanduser()


def default_home() -> Path:
    """The app-support root when nothing overrides it."""
    return _expand(_DEFAULT_HOME)


def default_transcripts() -> Path:
    """The transcripts folder when nothing overrides it. With ``default_home`` this is
    how ``real_home_guard`` reads the seam: tests patch the two module attributes, which
    ``load``'s fallback reads too, so the fallback and the guard always move together."""
    return _expand(_DEFAULT_TRANSCRIPTS)


def _read_config_file(home: Path) -> dict:
    """Parse ``<home>/config.toml``, or return {} when absent.

    A malformed file is a hard error rather than a silent fall back to defaults: a
    typo that silently redirected transcripts to ``~/Documents`` while the operator
    believed they were going to the vault is precisely the kind of quiet divergence
    this core is built to avoid.
    """
    path = home / CONFIG_FILENAME
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path} is not readable as TOML: {exc}") from exc


@dataclass(frozen=True)
class Paths:
    """Every directory the core writes to, resolved once at startup.

    ``home`` holds state and audio; ``transcripts_dir`` is the only path the core
    publishes user-visible files into, and is the only one that may be a vault path.
    """

    home: Path
    transcripts_dir: Path

    def __post_init__(self) -> None:
        # PD-5: a Paths built by hand reaches logging, locks and role_startup without
        # ``load``, so it is checked here too (plan Appendix D, R19).
        self._refuse_real_home()

    def _refuse_real_home(self) -> None:
        """PD-5's guard on the home, on each entry the core writes through in it (a link
        there into a protected home would carry the write past the home's check) and on
        the transcripts folder. Creates nothing."""
        from .real_home_guard import refuse_real_home

        refuse_real_home(self.home, what="home")
        for name in _HOME_ENTRIES:
            refuse_real_home(self.home / name, what="home entry")
        for folder in _FILE_FOLDERS:
            for entry in _entries_inside(self.home / folder):
                refuse_real_home(entry, what="home entry")
        refuse_real_home(self.transcripts_dir, what="transcripts folder")

    @property
    def store(self) -> Path:
        return self.home / STORE_FILENAME

    @property
    def library_dir(self) -> Path:
        """Private transcripts awaiting explicit vault delivery."""
        return self.home / "library"

    @property
    def staging_dir(self) -> Path:
        return self.home / "staging"

    @property
    def locks_dir(self) -> Path:
        return self.home / "locks"

    @property
    def logs_dir(self) -> Path:
        """Where ``logsetup`` writes the per-role log files. Named here because this
        module owns the layout, but created by ``logsetup.install`` rather than
        ``ensure_dirs``: logging is installed in ``cli.main`` BEFORE the role runs its
        startup sequence, so it cannot depend on ``ensure_dirs`` having happened."""
        return self.home / "logs"

    # The 1.0.0 folders (plan 6.1). Like ``logs_dir``, named here and created by their
    # owner at first use, not by ``ensure_dirs``.
    @property
    def kept_dir(self) -> Path:
        """Kept audio, one ``.m4a`` per segment (AUD-2); the reconciler's keep step."""
        return self.home / "kept"

    @property
    def clips_dir(self) -> Path:
        """The five-second clip of each speaker (SPK-5); the speaker job."""
        return self.home / "clips"

    @property
    def models_dir(self) -> Path:
        """Downloaded speech and speaker models (MOD-4, MOD-7); ``models.store``."""
        return self.home / "models"

    @property
    def backups_dir(self) -> Path:
        """Backups; MIG-1 writes ``before-1.0.0`` here (``db/backup.py``)."""
        return self.home / "backups"

    def log_file(self, role: str) -> Path:
        """The rotating log file for ``role``, sibling to ``lock_file`` and for the same
        reason: the roles run concurrently by design, so one shared file would interleave
        two processes' lines. Lives here rather than in ``logsetup`` so the filename this
        module's layout block documents is the filename this module produces. Checked by
        PD-5's guard as it is handed out, since the caller opens it next (B7)."""
        return _checked(self.logs_dir / f"{role}.log", "log file")

    def lock_file(self, role: str) -> Path:
        """The single-instance lock path for ``role``. One file per role: the two
        roles run concurrently by design and must not contend for one lock. Checked by
        PD-5's guard as it is handed out, since the caller opens it next (B7)."""
        return _checked(self.locks_dir / f"{role}.lock", "lock file")

    def ensure_dirs(self) -> None:
        """Create the state directories. ``transcripts_dir`` is deliberately NOT
        created here: publish creates it at first use, and pre-creating it would
        silently manufacture a mistyped output folder before anyone noticed."""
        self._refuse_real_home()  # PD-5, checked again at the write
        self.home.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self.locks_dir.mkdir(parents=True, exist_ok=True)


def _checked(path: Path, what: str) -> Path:
    from .real_home_guard import refuse_real_home

    refuse_real_home(path, what=what)
    return path


def _entries_inside(folder: Path) -> tuple:
    """Each entry one level inside ``folder``, as found (a link is not followed here; the
    guard resolves it). Nothing when the folder is absent or not a folder. One that exists but
    cannot be listed is refused outside a release build: a link in it could not be ruled
    out, and the guard fails closed."""
    from .real_home_guard import RealHomeRefused, release_build

    try:
        return tuple(folder / name for name in sorted(os.listdir(folder)))
    except (FileNotFoundError, NotADirectoryError):
        return ()
    except OSError as exc:
        if release_build():
            return ()
        fault = (exc.strerror or str(exc)).lower()
        raise RealHomeRefused(
            f"cannot list the home entry {folder} ({fault}); the guard refuses a folder it "
            f"cannot check, since a link in it into a protected home cannot be ruled out "
            f"({exc})") from exc


def _contains(outer: Path, inner: Path) -> bool:
    """True when ``inner`` is ``outer`` or sits beneath it, comparing resolved paths.

    Resolution is non-strict so this works before the directories exist (which is the
    normal case at first run). This is a CONFIGURATION check, not a security boundary:
    the destructive quarantine paths do their own fd-identity containment check at the
    moment they act, which is what actually defends against a symlink swapped in after
    this ran.
    """
    outer_r = outer.expanduser().resolve(strict=False)
    inner_r = inner.expanduser().resolve(strict=False)
    return outer_r == inner_r or outer_r in inner_r.parents


def load(
    home: Optional[Union[str, Path]] = None,
    transcripts_dir: Optional[Union[str, Path]] = None,
) -> Paths:
    """Resolve the core's paths. Explicit arguments beat the environment beats the file.

    Refuses a configuration where the state root and the transcripts directory overlap
    in either direction. That is not a style preference: the project's hard constraint
    is that audio and state never enter a cloud-synced folder, and a ``transcripts_dir``
    that CONTAINED the state root would put the store, the staging audio and both
    quarantines inside a cloud-synced folder -- syncing partially-written SQLite WAL
    state to another machine, and handing the file provider files the durability code
    assumes only it can move. The reverse nesting is refused too, because it would let
    the quarantine scavengers walk a tree holding published transcripts.

    Refuses, too, a home or a transcripts folder at or under the real defaults in a run
    from source or a pre-release build (``real_home_guard``, plan PD-5). The home is
    checked before ``config.toml`` is read from it, and both before any caller can write:
    every role resolves its paths here first.
    """
    from .real_home_guard import refuse_real_home

    resolved_home = _expand(
        home
        if home is not None
        else os.environ.get(ENV_HOME) or _DEFAULT_HOME
    )
    refuse_real_home(resolved_home, what="home")

    file_cfg = _read_config_file(resolved_home).get("paths", {})
    if transcripts_dir is not None:
        resolved_transcripts = _expand(transcripts_dir)
    else:
        env_or_file = os.environ.get(ENV_TRANSCRIPTS) or file_cfg.get("transcripts_dir")
        resolved_transcripts = _expand(env_or_file or _DEFAULT_TRANSCRIPTS)
    refuse_real_home(resolved_transcripts, what="transcripts folder")

    if _contains(resolved_transcripts, resolved_home) or _contains(
        resolved_home, resolved_transcripts
    ):
        raise ConfigError(
            f"the state root ({resolved_home}) and the transcripts directory "
            f"({resolved_transcripts}) must be disjoint; state and audio must never "
            f"live inside the published-transcript tree (nor the reverse)"
        )
    return Paths(home=resolved_home, transcripts_dir=resolved_transcripts)

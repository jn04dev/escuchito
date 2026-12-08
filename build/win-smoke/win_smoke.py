"""Windows x64 build-smoke for the Escuchito V2 capture stack (PL - Escuchito V2, task 10).

Retires ONE risk: does an x64 Windows Python bundle with bleak (WinRT backend),
winrt, sounddevice (PortAudio), and a vendored opus.dll build and IMPORT?

Explicitly NOT: a benchmark, and NOT hardware-in-the-loop. No BLE adapter and no
microphone are needed to IMPORT these libraries, which is the whole point of a
build-smoke. Representative-for-benchmarks is a later, on-hardware concern
(pilot x64 laptop, plan Phase 4/5).

Exit 0 = every import + the opus ctypes load succeeded. Exit 1 = something broke,
with each failure printed. Runs both unfrozen (in CI, after pip install) and
frozen (from the PyInstaller onedir bundle).
"""
import ctypes
import os
import platform
import struct
import sys


def _bits():
    return struct.calcsize("P") * 8


def find_opus_dll():
    """Resolve the vendored opus.dll across unfrozen (env/script dir) and frozen
    (sys._MEIPASS / exe dir / _internal) layouts."""
    cands = []
    env = os.environ.get("OPUS_DLL_PATH")
    if env:
        cands.append(env)
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    for d in (base, os.path.join(base, "_internal"), exe_dir,
              os.path.join(exe_dir, "_internal")):
        cands.append(os.path.join(d, "opus.dll"))
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def main():
    print(f"[env] python {platform.python_version()} arch={platform.machine()} "
          f"{_bits()}-bit frozen={getattr(sys, 'frozen', False)}", flush=True)
    if _bits() != 64:
        print("SMOKE FAILED: expected x64 (64-bit) Python")
        sys.exit(1)

    failures = []

    # bleak + WinRT backend (importing the backend pulls the winrt-Windows.* projections)
    try:
        import bleak
        from bleak.backends.winrt.client import BleakClientWinRT  # noqa: F401
        # bleak 3.0.2 does not expose bleak.__version__; use package metadata.
        try:
            from importlib.metadata import version as _pkg_version
            bver = _pkg_version("bleak")
        except Exception:
            bver = getattr(bleak, "__version__", "?")
        print(f"[ok] bleak {bver} + WinRT backend import", flush=True)
    except Exception as e:
        failures.append(f"bleak/winrt-backend: {e!r}")

    # explicit winrt projection import (the Windows BLE surface bleak binds to)
    try:
        import winrt.windows.devices.bluetooth as _wb  # noqa: F401
        print("[ok] winrt.windows.devices.bluetooth import", flush=True)
    except Exception as e:
        failures.append(f"winrt-bluetooth: {e!r}")

    # sounddevice (loads bundled PortAudio; no audio device needed to import)
    try:
        import sounddevice as sd
        try:
            pa = sd.get_portaudio_version()[1]
        except Exception:
            pa = "?"
        print(f"[ok] sounddevice {sd.__version__} (PortAudio: {pa})", flush=True)
    except Exception as e:
        failures.append(f"sounddevice: {e!r}")

    # vendored opus.dll: ctypes load + version string (validates the section-6 vendoring path)
    try:
        dll = find_opus_dll()
        if not dll:
            raise FileNotFoundError("opus.dll not found in any candidate path "
                                    "(set OPUS_DLL_PATH or bundle beside the exe)")
        lib = ctypes.CDLL(dll)
        lib.opus_get_version_string.restype = ctypes.c_char_p
        ver = lib.opus_get_version_string().decode(errors="replace")
        print(f"[ok] opus.dll loaded: {ver}  <- {dll}", flush=True)
    except Exception as e:
        failures.append(f"opus-dll: {e!r}")

    if failures:
        print("\nSMOKE FAILED:")
        for f in failures:
            print("  -", f)
        sys.exit(1)
    print("\nSMOKE PASSED: bleak+winrt, sounddevice, and opus.dll all import/load on x64 Windows")


if __name__ == "__main__":
    main()

"""Runtime hook of the frozen core: ask every bundled library not to report usage (NFR-5).

No bundled library sends telemetry on macOS today (ONNX Runtime's is Windows-only); this
keeps the opt-out set for one that may. The Hugging Face and tokenizers settings left
with those packages (REM-4).
"""
import os
os.environ["DO_NOT_TRACK"] = "1"

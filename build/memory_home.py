"""Where a measured run of ``build/smoke_memory.py`` may start (PD-5, PKG-4; plan 7.2, 7.3).

Two rules, both checked before the run creates or starts anything:

* PD-5. The run's final environment (``--home`` and ``--transcripts`` laid over the
  caller's) passes ``build/run_scratch.py``'s checks, so neither option can reach a real
  home, a real export folder or the real model cache, even when the caller started the
  run through ``run_scratch.py`` with other values. For a frozen build at the release
  version the core's own guard is off, so this is the only layer (A2's SAT-2).
* A first run. The home is new, empty, or holds only ``models/`` with catalogue model
  folders in it: the speaker models resolve only from the home (B2, ``--speakers``), and
  any other state (a store, settings, logs) would make the reading not a first run's.
  Without ``--speakers`` only the speech model's folder may be there, so speaker
  labelling cannot run unasked.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Mapping, Optional

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / "core")]
import run_scratch  # noqa: E402 - build/run_scratch.py, PD-5's outer layer
from escuchito_core.config import ENV_HOME, ENV_TRANSCRIPTS  # noqa: E402 - this checkout's core
from escuchito_core.models.store import catalogue  # noqa: E402

Refused = run_scratch.Refused


def checked(environ: Mapping[str, str], *, home: Optional[str], transcripts: Optional[str],
            speakers: bool) -> dict[str, str]:
    """The environment to start the run with (its folders in the one form
    ``run_scratch.scratch_env`` checked), or ``Refused`` naming the first fault."""
    given = {ENV_HOME: home, ENV_TRANSCRIPTS: transcripts}
    env = run_scratch.scratch_env({**environ, **{name: value for name, value in given.items() if value}})
    problem = _home_problem(Path(env[ENV_HOME]), speakers=speakers)
    if problem:
        raise Refused(problem)
    return env


def _home_problem(home: Path, *, speakers: bool) -> Optional[str]:
    entries = sorted(os.listdir(home)) if home.is_dir() else ["(not a folder)"] if home.exists() else []
    models = home / "models"
    if entries not in ([], ["models"]) or (entries and (models.is_symlink() or not models.is_dir())):
        return f"--home must be new, empty or hold only a models/ folder: {home} holds {', '.join(entries)}"
    kinds = {model["id"]: model["kind"] for model in catalogue()["models"]}
    for folder in sorted(models.iterdir()) if entries else []:
        if folder.is_symlink() or not folder.is_dir() or folder.name not in kinds:
            return f"{folder} is not a catalogue model's folder"
        if not speakers and kinds[folder.name] != "speech":
            return f"{folder} is a speaker model's: without --speakers the home holds the speech model only"
    return None

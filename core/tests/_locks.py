"""Helper for tests that must satisfy a lock-gated signature.

``commands.reclaim_inflight``, ``pipeline.recovery.reconcile_all`` and
``SessionEngine.reattach`` all require a held ``runtime.InstanceLock``. Most unit
tests exercise what those functions DO, not the acquisition of the lock, and should
not each need a temp directory and a real ``flock`` to say so.

Constructing the token directly here is deliberate and is not a hole in the guarantee.
The token exists to stop a production call site from reaching a recovery operation
WITHOUT having taken the lock -- an anti-mistake device enforced by the call signature.
It was never a capability that a same-process caller could not mint; a test that
imports the class is not the threat it addresses.

Tests that exercise acquisition, release, refusal, and the startup ordering use the
real ``runtime.single_instance_lock`` context (see ``test_runtime`` and
``test_startup``), and the released-token and wrong-role paths are asserted there.
"""
from __future__ import annotations

from pathlib import Path

from escuchito_core import runtime


def held(
    role: str = runtime.SUPERVISOR, path: str = "/tmp/escuchito-test.lock"
) -> runtime.InstanceLock:
    """A held token for ``role``, for unit tests not exercising the lock itself."""
    return runtime.InstanceLock(role, Path(path))

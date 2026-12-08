"""One rule for a device address: its shape, and the one form it is compared and stored in.

On macOS the address of a Bluetooth device is CoreBluetooth's identifier for it on this
Mac: a UUID, reported in upper case, and matched by the system in any case. So the same
pendant can be named by two different strings, and a plain ``==`` on them is not a test
of "the same device". Everything that compares an address, builds a settings key from
one, or takes one from an RPC call goes through ``canonical_address`` (or
``same_address``, which uses it): it checks the shape and returns the upper-case form. A
string that is not a UUID names no device this Mac can reach, and is refused.

The sites: the recognise scan and check and the registry; the supervisor's read of the
claim, the claimed-device matcher in ``BleakOmiLink``, and ``AppService``'s snapshot and
rename checks (these four compared raw until M2DRG1C-01); and Empty pendant, whose delete
goes only to the address its confirmation names (``StorageSync.delete_index_zero``).
"""
from __future__ import annotations

import re
from typing import Any, Optional

from .claim import read_claim

_UUID = re.compile(r"[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")


class InvalidAddress(ValueError):
    """Not the shape of a device address."""


def canonical_address(address: Any) -> str:
    """``address`` in its one canonical form, or ``InvalidAddress`` if it is not one."""
    if isinstance(address, str) and _UUID.fullmatch(address):
        return address.upper()
    raise InvalidAddress("that is not a device address")


def same_address(a: Any, b: Any) -> bool:
    """Whether two addresses name one device. One that does not validate names none."""
    try:
        return canonical_address(a) == canonical_address(b)
    except InvalidAddress:
        return False


def claimed_address(conn) -> Optional[str]:
    """The claimed device's address in canonical form, or None when nothing is claimed.

    A stored claim that does not validate also gives None: it can equal no address that
    does, so nothing can be mistaken for it.
    """
    claim = read_claim(conn)
    if claim is None:
        return None
    try:
        return canonical_address(claim.address)
    except InvalidAddress:
        return None

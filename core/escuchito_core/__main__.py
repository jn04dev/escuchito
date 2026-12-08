"""Package entry point: enable ``python -m escuchito_core <role>``.

The frozen binary WILL role-switch on argv through ``cli.main`` (that packaging is task 41
and does not exist yet); this shim makes the same entry reachable in development without
having to name the ``cli`` submodule (``python -m escuchito_core.cli``), and is currently
the ONLY process entry point in the package.

Roles: supervisor | worker | record | claim | cli. ``cli.ROLES`` is the authority -- this
list said four and omitted ``claim``, which is the one role that must run before any device
capture works at all.
"""
from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())

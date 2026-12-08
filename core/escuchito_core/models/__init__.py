"""Downloadable models: where they live, whether they are installed, and their RPC methods.

``store`` holds the seam the rest of the core reads (``SPEECH_MODEL_ID``, ``resolve``,
``health_check``, ``obsolete_repos``); ``service`` holds the ``models.*`` methods. Lane L03
wrote both as stubs; lane L06 fills them (plan 6.2).
"""

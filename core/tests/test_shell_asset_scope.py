"""The shell's asset scope finds the app home as ``config`` does (AUD-4, plan L15).

The shell grants Tauri's asset protocol read access, at run time, to two folders of the
app home. It finds that home itself, in Rust (``shell/src-tauri/src/asset_scope.rs``),
so these tests hold the Rust constants equal to the core's: the variable that names the
home, the default home under the user's home folder, and the two granted folders. If
the two sides drift apart, an ``ESCUCHITO_HOME`` profile plays nothing, or the shell
grants a folder the core does not write kept audio to.

They compare with ``config.ENV_HOME``, ``config.default_home()`` and ``Paths``, never
with ``config.load()``: with nothing set, ``load()`` is refused in a run from source
(PD-5; plan L15, re-check 2 F7). The Rust tests cover how the shell reads the
variable (set, empty, ``~``, relative).
"""

import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import config

ASSET_SCOPE_RS = Path(__file__).resolve().parents[2] / "shell" / "src-tauri" / "src" / "asset_scope.rs"


def _rust_source() -> str:
    return ASSET_SCOPE_RS.read_text(encoding="utf-8")


def _str_const(name: str) -> str:
    """The value of ``pub const <name>: &str = "...";``, which must appear exactly once."""
    found = re.findall(rf'^pub const {name}: &str = "([^"\\]*)";$', _rust_source(), re.M)
    if len(found) != 1:
        raise AssertionError(f"{ASSET_SCOPE_RS} must declare {name} once as a plain &str, found {found}")
    return found[0]


def _granted() -> tuple:
    """The names in ``pub const GRANTED: [&str; N] = [...];``, in order."""
    found = re.findall(r'^pub const GRANTED: \[&str; (\d+)\] = \[([^\]]*)\];$', _rust_source(), re.M)
    if len(found) != 1:
        raise AssertionError(f"{ASSET_SCOPE_RS} must declare GRANTED once on one line, found {found}")
    count, body = found[0]
    names = tuple(re.findall(r'"([^"\\]*)"', body))
    if len(names) != int(count):
        raise AssertionError(f"GRANTED declares {count} names but lists {names}")
    return names


class ShellAssetScopeAgreesWithConfigTest(unittest.TestCase):
    def test_the_home_variable_is_config_env_home(self):
        self.assertEqual(_str_const("ENV_HOME"), config.ENV_HOME)

    def test_the_default_home_is_config_default_home(self):
        # The shell joins DEFAULT_HOME to $HOME, as expanduser does for config's default.
        with tempfile.TemporaryDirectory() as user_home, mock.patch.dict(os.environ, {"HOME": user_home}):
            self.assertEqual(Path(user_home) / _str_const("DEFAULT_HOME"), config.default_home())

    def test_the_granted_folders_are_paths_kept_and_clips_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = config.Paths(home=Path(tmp) / "home", transcripts_dir=Path(tmp) / "transcripts")
            expected = (
                paths.kept_dir.relative_to(paths.home).as_posix(),
                paths.clips_dir.relative_to(paths.home).as_posix(),
            )
            self.assertEqual(_granted(), expected)
            self.assertNotIn(paths.staging_dir.relative_to(paths.home).as_posix(), _granted())


if __name__ == "__main__":
    unittest.main()

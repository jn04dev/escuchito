"""The backend factory takes the inputs its one engine needs (lane L33, L05 row 1)."""
import inspect
import unittest

from escuchito_core.asr import get_backend


class FactoryTest(unittest.TestCase):
    def test_the_model_id_and_paths_are_required_by_the_factory_itself(self):
        """A call with no model or paths is refused by the factory's own signature, so no
        call that looks valid fails later inside the engine's constructor."""
        params = inspect.signature(get_backend).parameters
        for name in ("model_id", "paths"):
            self.assertIn(name, params)
            self.assertEqual(params[name].kind, inspect.Parameter.KEYWORD_ONLY, name)
            self.assertIs(params[name].default, inspect.Parameter.empty, name)
        self.assertFalse(any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()))


if __name__ == "__main__":
    unittest.main()

"""Bench comparison tests (slm_model_compare, slm_parse_eval) are superseded by the replay bench.

Old tests imported parse_actions / build_context from parse.py which are removed in Design C.
The replay bench (baseline-syn-slm.json) covers the same ground against the Design C pipeline.
"""

import unittest


class TestSlmCompareRemoved(unittest.TestCase):

    def test_parse_removed_symbols_gone(self):
        import importlib
        import thirties_core.brains.slm.parse as p
        for sym in ("SYSTEM_PROMPT", "ACTION_SCHEMA", "parse_actions", "build_context"):
            self.assertFalse(hasattr(p, sym), f"{sym} should be removed from parse.py")

"""Formerly tested steps.py (clause splitting by regex). steps.py is deleted in Design C.

This file is kept as a placeholder to avoid import errors from any runner that
discovers tests by filename. All old tests are superseded by test_slm_lenses.py.
"""

import unittest


class TestStepsRemoved(unittest.TestCase):

    def test_steps_module_gone(self):
        with self.assertRaises(ImportError):
            from thirties_core.brains.slm import steps  # noqa: F401

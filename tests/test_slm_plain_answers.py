"""Formerly tested the old brain's _do_question / plain-line formatting.

Those internal methods (_do_question, _message, _list_named) are removed in Design C.
The pipeline brain's replies are tested via test_slm_lenses.py and test_slm_brain.py.
"""

import unittest

from tests.test_slm_brain import SlmTestCase


class TestPlainAnswersStub(SlmTestCase):

    def test_respond_returns_str(self):
        """respond() returns a string; plain-line formatting is now the SAY stage's job."""
        reply = self.brain.respond("List the planned blocks.")
        self.assertIsInstance(reply, str)

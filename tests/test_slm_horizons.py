"""Formerly tested horizon_talk.py which is deleted in Design C.

Horizon integration with SlmBrain is now handled via the period verb
in the lenses pipeline. See test_slm_lenses.py for pipeline tests.
"""

import unittest

from tests.test_slm_brain import SlmTestCase


class TestHorizonsStub(SlmTestCase):

    def test_respond_does_not_crash(self):
        """The pipeline brain handles horizon-related messages without horizon_talk.py."""
        reply = self.brain.respond("What is on this week's plan?")
        self.assertIsInstance(reply, str)

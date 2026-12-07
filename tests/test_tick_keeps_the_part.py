"""A tick in the app's own controls never moves a routine's other steps out of their part.

The Day page ticks a step with the click as its end. That was read as the user reporting the step ran long, and the
time it now covered was credited as an overrun: the next step of the same part was "displaced" and put after the
following part. A tick says when it was ticked, not that it ran long; and an overrun never takes a routine's step out
of its part.
"""

import unittest
from datetime import timedelta

from tests.fixtures import at
from tests.test_routines import RoutineCase, TITLES
from thirties_core.astronomy import set_debug_time
from thirties_core.plan_log import caused_by

FIRST = ["Mix the developer", "Set the timer dial", "Load the film reels", "Check the safelight",
         "Label the bottles", "Clip the hangers", "Stack the paper"]
SECOND = ["Book the next session", "Lock the cabinet"]


class DarkroomCase(RoutineCase):
    def setUp(self):
        super().setUp()
        TITLES["n_dark"] = "Open the darkroom"
        self.api.notes["n_dark"] = {"id": "n_dark", "body": "".join(f"- [ ] {s}\n" for s in FIRST + SECOND)}
        self.catalog.set_role("n_dark", "routine", "Open the darkroom")
        self.api.notes["n_routine"]["body"] = ""
        self.api.notes["n_clean"]["body"] = ""
        self.tools = self.tools_for(self.t.day_plan.target_date)
        set_debug_time(at("06:40"))
        self.tools.execute("put_routine", {"routine": "Open the darkroom",
                                           "parts": [{"start": "7:10 AM", "items": FIRST},
                                                     {"start": "8:20 AM", "items": SECOND}]})
        self.second_start = self.span(SECOND[0]).start_dt

    def tearDown(self):
        set_debug_time(None)
        super().tearDown()

    def span(self, title):
        return next(s for s in self.tools.day_plan.spans if s.title == title)

    def tick(self, title, when):
        set_debug_time(when)
        with caused_by("Day page"):  # as the Day page runs it: the app's own control, finished at the click
            self.tools.by_hand = True
            try:
                return self.tools.execute("log_outcome", {"event": self.span(title).id, "status": "done",
                                                          "finished": when.strftime("%-I:%M %p")})
            finally:
                self.tools.by_hand = False


class TestATickKeepsThePart(DarkroomCase):
    def test_ticking_a_step_late_moves_no_other_step(self):
        before = {t: (self.span(t).start_dt, self.span(t).end_dt) for t in FIRST[1:]}
        out = self.tick(FIRST[0], at("07:27") + timedelta(seconds=15))
        self.assertTrue(out.startswith("Marked"), out)
        self.assertNotIn("just moved", out)
        for title, (start, end) in before.items():
            with self.subTest(step=title):
                self.assertEqual((self.span(title).start_dt, self.span(title).end_dt), (start, end))
                self.assertLess(self.span(title).start_dt, self.second_start)  # still in its own part

    def test_a_reported_overrun_never_takes_a_step_out_of_its_part(self):
        set_debug_time(at("07:27"))
        out = self.tools.execute("log_outcome", {"event": self.span(FIRST[0]).id, "status": "done",
                                                 "started": "7:10 AM", "finished": "7:26 AM"})
        self.assertTrue(out.startswith("Marked"), out)
        for title in FIRST[1:]:
            with self.subTest(step=title):
                self.assertLess(self.span(title).start_dt, self.second_start)


if __name__ == "__main__":
    unittest.main()

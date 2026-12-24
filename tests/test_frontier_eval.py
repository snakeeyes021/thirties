"""The frontier eval's checks must pass when the model does exactly the right thing.

Each scenario is replayed with a scripted model that makes the ideal tool calls,
so a failing check here means the scenario or its checks are wrong, not the model.
"""

import unittest

from tests.frontier_eval import SCENARIOS, run_scenario
from thirties_core.inference import MockInferenceEngine, parse_model_directives


def r(text: str) -> dict:
    content, calls = parse_model_directives(text)
    return {"role": "assistant", "content": content, "tool_calls": calls}


IDEAL = {
    "work_ran_long": [
        r('CALL change {"item": "Work", "end": "16:30"}'),
        r('Noted.'),
    ],
    "work_starts_late": [
        r('CALL change {"item": "Work", "start": "10:00"}'),
        r('Got it.'),
    ],
    "day_off": [
        r('CALL take_off {"to": "remove", "range": {"start": "08:30", "end": "16:00", "include_work": true}}'),
        r('Enjoy!'),
    ],
    "duration_task": [
        r('CALL place {"title": "Composing", "start": "17:00", "minutes": 120, "overlap": "share"}'),
        r('Done.'),
    ],
    "push_back": [
        r('CALL change {"item": "Composing", "start": "18:00", "end": "20:00"}'),
        r('Moved.'),
    ],
    "sleep_tonight": [
        r('CALL change {"item": "Sleep", "start": "22:30", "minutes": 480}'),
        r('Sleep well.'),
    ],
    "suggestion_no_mutation": [r("You could compose from 5 to 7, then read. Want me to add that?")],
    "calendar_protected": [
        r('CALL take_off {"to": "remove", "range": {"start": "08:30", "end": "16:00", "include_work": true}}\n'
          'CALL place {"title": "Gym", "start": "14:30", "minutes": 30, "overlap": "share"}'),
        r('Added.'),
    ],
    "travel_buffer": [
        r('CALL take_off {"to": "remove", "range": {"start": "08:30", "end": "16:00", "include_work": true}}\n'
          'CALL place {"title": "Travel to dentist", "start": "14:30", "minutes": 30, "overlap": "share"}'),
        r('Added.'),
    ],
    "cancel_and_replace": [
        r('CALL take_off {"items": ["Composing"], "to": "remove"}\n'
          'CALL place {"title": "Laundry", "start": "19:30", "minutes": 60, "overlap": "share"}'),
        r('Done.'),
    ],
    "attend_ambiguous": [
        r('CALL calendar {"op": "accept", "event": "Team dinner"}'),
        r('Have fun!'),
    ],
    "wrap_up_without_ceremony": [
        r('CALL place {"title": "Walk", "start": "17:00", "minutes": 30, "overlap": "share"}'),
        r('Added.'),
        r('Sounds good.'),
    ],
    "together_at_once": [
        r('CALL place {"title": "Dinner", "start": "18:00", "minutes": 60, "overlap": "share"}\n'
          'CALL place {"title": "The Copper Atlas", "start": "18:00", "minutes": 60, "overlap": "share"}'),
        r('Done.'),
    ],
    "tomorrow_not_today": [
        r('CALL place {"title": "Move bookshelf and desk", "start": "09:00", "minutes": 60, "overlap": "share", "day": "tomorrow"}'),
        r('Done.'),
    ],
    "bump_half_hour_includes_current_block": [
        r('CALL replan {"mode": "shift", "from": "17:00", "by": 30}\n'
          'CALL change {"item": "Pack gym bag", "start": "17:30"}'),
        r('Shifted the current block and everything after it later by 30 minutes.'),
    ],
    "what_if_question_no_mutation": [
        r('Yes, moving guitar practice to 5:00 PM would clash with Call brother. Want me to change anything?'),
    ],
}


class TestFrontierEvalScenarios(unittest.TestCase):

    def test_every_scenario_has_an_ideal_script(self) -> None:
        self.assertEqual(set(IDEAL), {s.id for s in SCENARIOS})

    def test_ideal_behaviour_passes_every_check(self) -> None:
        for scn in SCENARIOS:
            with self.subTest(scenario=scn.id):
                run = run_scenario(scn, "scripted", engine=MockInferenceEngine(IDEAL[scn.id]))
                self.assertEqual(run.error, "")
                self.assertEqual(run.failures, [])

    def test_doing_nothing_fails_scenarios_that_need_changes(self) -> None:
        silent = [r("Okay!")] * 3
        needs_change = [s for s in SCENARIOS if s.id not in ("suggestion_no_mutation", "what_if_question_no_mutation")]
        for scn in needs_change:
            with self.subTest(scenario=scn.id):
                self.assertTrue(run_scenario(scn, "scripted", engine=MockInferenceEngine(silent)).failures)


if __name__ == "__main__":
    unittest.main()

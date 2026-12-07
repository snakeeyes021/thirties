"""The routine blocks the app placed stay where they are when other things go on the plan.

What went wrong: the app placed a morning routine as two blocks, with an errand and a chore planned
across them and a project's pieces later on. The assistant then put the afternoon on with propose_day, more of the
project's pieces among it. The routine came out scattered: some steps left in its first block, others further on
with steps of its second block, the rest in the afternoon. Keeping the project's pieces back to back
(project_pieces.keep_together) laid out every flexible item on the day again, the routine's steps among them, one
after another, so the items sharing the routine's time pushed its steps apart.

A routine's step keeps its time and stays with its part; the other items go around it, or later. An item that
already shared a step's time isn't moved off it.

On invented items only: a kiln room's opening routine and a bike co-op's raffle.
"""

from datetime import timedelta

from tests.fixtures import DAY, at
from tests.test_routines import RoutineCase, TITLES
from thirties_core import routine_profile
from thirties_core.astronomy import set_debug_time
from thirties_core.lists import ListCatalog
from thirties_core.models import SpanStatus, TaskItem
from thirties_core.plan_tools import NOT_DONE

FIRST = ["Open the shutters", "Count the cones", "Stir the slip", "Dust the shelves"]
SECOND = ["Sweep the wedging table", "Log the firing"]  # Log the firing isn't in the note: placed with it
RAFFLE = ("- [ ] Raffle cards\n"
          "    - [ ] Gather the donor list\n"
          "    - [ ] Write the cards\n"
          "    - [ ] Address the envelopes\n"
          "    - [ ] Post the cards\n"
          "- [ ] Print the tickets\n")


def raffle(tid, title, parent=None):
    return TaskItem(id=tid, source_notebook="1. Tasks", title=title, is_checkbox_item=True,
                    parent_note_title="Bike co-op raffle", parent_note_id="n_raffle", parent_task_id=parent)


class RoutineAndRaffleCase(RoutineCase):
    """A day off: the kiln room's opening routine set up by the app at 8:30 and 9:00, an errand and a chore
    planned across it, and two of the raffle's pieces after lunch."""

    def setUp(self):
        super().setUp()
        TITLES["n_kiln"] = "Kiln room opening"
        self.addCleanup(TITLES.pop, "n_kiln", None)
        self.api.notes["n_kiln"] = {"id": "n_kiln", "body": "".join(f"- [ ] {s}\n" for s in FIRST + SECOND[:1])}
        self.catalog.set_role("n_kiln", "routine", "Kiln room opening")
        self.api.notes["n_routine"]["body"] = ""  # the other routines have nothing due today
        self.api.notes["n_clean"]["body"] = ""
        self.api.notes["n_raffle"] = {"id": "n_raffle", "title": "Bike co-op raffle", "body": RAFFLE}
        catalog = ListCatalog(self.sched.state_db)
        catalog.set_role("n_raffle", "project", "Bike co-op raffle")
        self.services.tasks += [raffle("t_cards", "Raffle cards"),
                                raffle("t_donors", "Gather the donor list", "t_cards"),
                                raffle("t_write", "Write the cards", "t_cards"),
                                raffle("t_address", "Address the envelopes", "t_cards"),
                                raffle("t_post", "Post the cards", "t_cards"),
                                raffle("t_tickets", "Print the tickets")]
        self.services.tasks[:] = catalog.apply(self.services.tasks)
        self.sched.config.general.work_days = ["mon", "tue", "wed", "fri"]  # Thursday off
        self.sched.state_db.delete_span(f"routine-{DAY.isoformat()}-work")
        self.t = self.tools_for(DAY)
        routine_profile.save_placement(self.t.assistant.routines, "Kiln room opening", [
            {"time": "8:30 AM", "items": FIRST}, {"time": "9:00 AM", "items": SECOND}])
        set_debug_time(at("07:45"))
        self.t.assistant.routines.set_up_current()  # the app places the routine, where it usually goes
        self.put("Pick up glaze", "8:30 AM")
        self.put("Clean the brushes", "9:00 AM")
        self.put("Raffle cards: Gather the donor list", "3:00 PM", "t_donors")
        self.put("Raffle cards: Write the cards", "6:30 PM", "t_write")
        self.placed = self.steps()

    def put(self, title, start, task_id=None, minutes=30):
        args = {"title": title, "start": start, "duration": f"{minutes} min", "alongside": True}
        if task_id:
            args.update(task_id=task_id, category="task")
        out = self.t.execute("add_event", args)
        self.assertFalse(out.startswith(NOT_DONE), out)

    def steps(self):
        """Where each of the routine's steps is: {step: (start, end)}."""
        out = {}
        for s in self.t.day_plan.spans:
            if s.title in FIRST + SECOND and s.status == SpanStatus.PLANNED:
                self.assertNotIn(s.title, out, "a step is on the plan twice")
                out[s.title] = (s.start_dt, s.end_dt)
        return out

    def start(self, title):
        return next(s.start_dt for s in self.t.day_plan.spans if s.title == title)

    def assert_routine_as_placed(self):
        self.assertEqual(self.steps(), self.placed)
        for names, block in ((FIRST, at("08:30")), (SECOND, at("09:00"))):
            for name in names:
                self.assertTrue(block <= self.placed[name][0] < block + timedelta(minutes=30), (name, self.placed))


class TestProposingTheAfternoon(RoutineAndRaffleCase):

    def propose(self):
        out = self.t.execute("propose_day", {"items": [
            {"item": "t_address", "start": "9:00 PM", "duration": "30 minutes"},
            {"item": "t_post", "start": "9:30 PM", "duration": "30 minutes"},
            {"item": "t_stamps", "start": "10:15 PM", "duration": "30 minutes"},
            {"item": "t_bank", "start": "8:15 PM", "duration": "30 minutes"}]})
        self.assertFalse(out.startswith(NOT_DONE), out)
        return out

    def test_the_routine_was_placed_in_its_two_blocks(self):
        self.assertEqual(set(self.placed), set(FIRST + SECOND))
        self.assert_routine_as_placed()

    def test_its_steps_keep_their_times_and_blocks(self):
        self.propose()
        self.assert_routine_as_placed()

    def test_what_shared_its_time_stays_there(self):
        self.propose()
        self.assertEqual(self.start("Pick up glaze"), at("08:30"))
        self.assertEqual(self.start("Clean the brushes"), at("09:00"))

    def test_the_raffles_pieces_still_go_back_to_back(self):
        self.propose()
        pieces = sorted(self.start(f"Raffle cards: {p}") for p in
                        ("Gather the donor list", "Write the cards", "Address the envelopes", "Post the cards"))
        self.assertEqual(pieces[-1] - pieces[0], timedelta(minutes=90))  # one stretch, nothing between
        self.assertEqual(pieces[0], at("15:00"))  # from where its first piece was


class TestAStretchRunningIntoIt(RoutineAndRaffleCase):

    def test_the_pieces_go_around_the_routine(self):
        from thirties_core.project_pieces import keep_together
        self.put("Print the tickets", "7:45 AM", "t_tickets", minutes=45)  # ends where the routine begins
        moved = keep_together(self.t)
        self.assertIn("Raffle cards: Gather the donor list", moved)
        self.assert_routine_as_placed()
        self.assertGreaterEqual(self.start("Raffle cards: Gather the donor list"), self.placed["Log the firing"][1])
        for name, (start, end) in self.placed.items():  # nothing newly put over a step
            for title in ("Raffle cards: Gather the donor list", "Raffle cards: Write the cards"):
                s = next(s for s in self.t.day_plan.spans if s.title == title)
                self.assertFalse(s.start_dt < end and start < s.end_dt, (title, name))


if __name__ == "__main__":
    import unittest
    unittest.main()

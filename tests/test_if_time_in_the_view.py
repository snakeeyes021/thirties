"""What the user keeps "if there's time" (add_to_today with only_if_time) is the last part of the standard view, in
the reply to that very turn and in show_schedule's view: also while Joplin is closed and the line is still queued.
Invented print-shop items; the day is the Today fixture's (tests/test_today.py)."""

from tests.fixtures import at, morning_sent
from tests.test_conversation import reply
from tests.test_today import TodayTestCase
from thirties_core.models import TaskItem
from thirties_core.astronomy import set_debug_time

KEEP = ["Recut the mat board", "Sort the ink drawer"]
CALLS = [
    {"name": "place", "arguments": {"title": KEEP[0], "when": "if_time", "overlap": "leave",
                                     "note": "Errands/Admin"}},
    {"name": "place", "arguments": {"title": KEEP[1], "when": "if_time", "overlap": "leave",
                                     "note": "Errands/Admin"}},
]
SAID = "recut the mat board and sort the ink drawer, both only if there's time"


class IfTimeInTheView(TodayTestCase):

    def setUp(self):
        super().setUp()
        set_debug_time(at("14:40"))
        self.sched.config.assistant.after_change = "rest"
        morning_sent(self.sched.state_db)
        from thirties_core.conversation import ConversationManager
        from thirties_core.inference import MockInferenceEngine
        self.engine = MockInferenceEngine()
        self.m = ConversationManager(self.t.day_plan, self.services.tasks, [], self.sched,
                                     joplin_engine=self.services.joplin, inference_engine=self.engine)

    def turn(self, said, calls, answer):
        self.engine.responses = [{"role": "assistant", "content": "", "tool_calls": calls}, reply(answer)]
        return self.m.send_user_message(said)

    def assertEndsWithTheSection(self, out):
        self.assertTrue(out.rstrip().endswith("If there's time:\n" + "\n".join(KEEP)), out)
        self.assertEqual(out.count("If there's time:"), 1, out)

    def check(self):
        out = self.turn(SAID, CALLS, "Both sit under if-there's-time.")
        self.assertEndsWithTheSection(out)
        out = self.turn("what's left today?", [{"name": "look", "arguments": {"show_schedule": True}}], "Here you go.")
        self.assertEndsWithTheSection(out)

    def test_with_joplin_open(self):
        self.check()

    def test_with_joplin_closed_the_queued_lines_still_show(self):
        self.api.ping = lambda: False
        self.check()
        self.assertNotIn("Recut the mat board", self.body("n_today"))  # still waiting for Joplin


class SkippingAnUnhomedLine(TodayTestCase):
    """A line typed straight under the heading, with only a notebook's drop box (so no home list for it): Skip must
    not delete the only copy."""

    TITLE = "Order spare gaskets"

    def setUp(self):
        super().setUp()
        from thirties_core.lists import ListCatalog
        from thirties_core.placement_lists import DropBoxScopes
        self.api.notes["n_today"]["body"] = f"## If there's time\n- [ ] {self.TITLE}\n"
        self.api.notes["n_quick"] = {"id": "n_quick", "body": "- [ ] Trim the wick\n"}
        ListCatalog(self.sched.state_db).set_role("n_quick", "dropbox", "Quick Inbox")
        DropBoxScopes(self.sched.state_db).set("n_quick", "notebook")

    def skip(self):
        self.t.by_hand = True
        return self.t.execute("if_there_is_time", {"item": self.TITLE, "action": "skip"})

    def assertKept(self, out):
        from thirties_core.day_lists import AheadLists
        waiting = [r["title"] for r in AheadLists(self.sched.state_db).all_records() if r["state"] == "waiting"]
        self.assertTrue(self.TITLE in self.body("n_today") or self.TITLE in waiting, (out, waiting))
        self.assertIn(self.TITLE, waiting, out)
        self.assertNotIn(self.TITLE, self.body("n_today"))
        self.assertIn(f"{self.TITLE} waits for ", out)

    def test_when_it_isnt_a_loaded_task(self):
        self.assertFalse([t for t in self.services.tasks if t.title == self.TITLE])
        self.assertKept(self.skip())

    def test_when_it_is_loaded_as_a_today_item(self):
        self.services.tasks.append(TaskItem(id="t_gaskets", source_notebook="1. Tasks", title=self.TITLE,
                                            is_checkbox_item=True, parent_note_title="Today To-Do",
                                            parent_note_id="n_today", list_role="today"))
        self.assertKept(self.skip())

    def test_the_same_for_a_plain_line_on_today(self):
        self.api.notes["n_today"]["body"] = f"- [ ] {self.TITLE}\n"
        self.assertKept(self.skip())


WORDED = ("Work on the garden shed", "Practice piano")  # titles whose wording reads like something ongoing


class SkippingAWordedOnlyCopy(TodayTestCase):
    """Wording never deletes a line whose only copy is on Today; only what's stored as coming back ends on a skip."""

    PATHS = ("if_time", "plain", "planned")

    def start(self, title, path, scope):
        from thirties_core.lists import ListCatalog
        from thirties_core.placement_lists import DropBoxScopes
        super().setUp()
        heading = "## If there's time\n" if path == "if_time" else ""
        self.api.notes["n_today"]["body"] = f"{heading}- [ ] {title}\n"
        self.api.notes["n_quick"] = {"id": "n_quick", "body": "- [ ] Trim the wick\n"}
        ListCatalog(self.sched.state_db).set_role("n_quick", "dropbox", "Quick Inbox")
        DropBoxScopes(self.sched.state_db).set("n_quick", scope)

    def skip(self, title, path):
        self.t.by_hand = True
        if path != "planned":
            return self.t.execute("if_there_is_time", {"item": title, "action": "skip"})
        self.t.execute("add_event", {"title": title, "start": "2:00 PM", "duration": "30 minutes"})
        span = next(s for s in self.t.day_plan.spans if s.title == title)
        return self.t.execute("log_outcome", {"event": span.id, "status": "skipped"})

    def waiting(self):
        from thirties_core.day_lists import AheadLists
        return [r["title"] for r in AheadLists(self.sched.state_db).all_records() if r["state"] == "waiting"]

    def each(self, check):
        for title in WORDED:
            for path in self.PATHS:
                with self.subTest(title=title, path=path):
                    check(title, path)

    def test_with_a_notebooks_drop_box_it_is_set_aside(self):
        def check(title, path):
            self.start(title, path, "notebook")
            out = self.skip(title, path)
            self.assertIn(title, self.waiting(), out)
            self.assertNotIn(title, self.body("n_today"))
            self.assertNotIn(title, self.body("n_quick"))
        self.each(check)

    def test_with_the_drop_box_for_everything_it_is_never_lost(self):
        def check(title, path):
            self.start(title, path, "all")
            out = self.skip(title, path)
            self.assertNotIn(title, self.body("n_today"))
            if path == "if_time":  # this one files it in the drop box first, so it needn't wait anywhere
                self.assertIn(title, self.body("n_quick"), out)
                self.assertNotIn(title, self.waiting(), out)
            else:
                self.assertTrue(title in self.body("n_quick") or title in self.waiting(), out)
        self.each(check)

    def assertEnded(self, title, path, out):
        from thirties_core.carry import OpenPool
        self.assertEqual(self.waiting(), [], out)
        self.assertNotIn(title.lower(), OpenPool(self.sched.state_db).all(), out)
        self.assertNotIn(f"- [ ] {title}", self.body("n_today"), out)
        self.assertNotIn(title, self.body("n_quick"), out)

    def test_a_to_do_that_only_mentions_a_meal_is_never_lost(self):
        titles = ("Plan the birthday dinner", "Shop for Christmas dinner", "Dinner table: fix the leg")
        for scope in ("notebook", "all"):
            for title in titles:
                for path in self.PATHS:
                    with self.subTest(scope=scope, title=title, path=path):
                        self.start(title, path, scope)
                        out = self.skip(title, path)
                        self.assertNotIn(title, self.body("n_today"))
                        if scope == "notebook":
                            self.assertIn(title, self.waiting(), out)
                        else:
                            self.assertTrue(title in self.body("n_quick") or title in self.waiting(), out)

    def test_a_bare_meal_still_ends(self):
        for scope in ("notebook", "all"):
            for title in ("Lunch", "Dinner", "Breakfast", "Eat lunch", "Have breakfast", "Grab dinner"):
                for path in self.PATHS:
                    with self.subTest(scope=scope, title=title, path=path):
                        self.start(title, path, scope)
                        out = self.skip(title, path)
                        self.assertEqual(self.waiting(), [], out)
                        self.assertNotIn(f"- [ ] {title}", self.body("n_today"), out)
                        # a drop box that covers everything files an If-there's-time line before it's skipped
                        if not (scope == "all" and path == "if_time"):
                            self.assertNotIn(title, self.body("n_quick"), out)

    def test_a_stored_routines_step_still_ends(self):
        from thirties_core.lists import ListCatalog
        def check(title, path):
            self.start(title, path, "notebook")
            self.api.notes["n_routine"] = {"id": "n_routine", "body": f"- [ ] {title}\n"}
            ListCatalog(self.sched.state_db).set_role("n_routine", "routine", "Studio opening")
            if path == "planned":  # planning the step puts the routine's own group on Today
                self.api.notes["n_today"]["body"] = ""
            self.assertEnded(title, path, self.skip(title, path))
        self.each(check)

    def test_a_stored_daily_routine_still_ends(self):
        from thirties_core.routines import RoutineBook, own_routine
        def check(title, path):
            self.start(title, path, "notebook")
            RoutineBook(self.sched.state_db).save(own_routine(title))
            self.assertEnded(title, path, self.skip(title, path))
        self.each(check)

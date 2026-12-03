"""Which assistant answers: one choice of three, the same in the main menu and in Preferences → Assistant.

- **The stored settings read as one choice.** Agent mode on (with Gemini) is one-shot agent mode, the brain "slm"
  is Thirties' own assistant (Gemma), "frontier" is Gemini, and nothing stored is Gemini.
- **Picking each choice writes its settings.** Gemma or Gemini turns Agent mode off; one-shot turns it on, on Gemini.
- **Gemma picked is Gemma used.** The next turn goes to the on-device brain, or says plainly what it still needs.
- **The environment can hold one-shot on.** The choice then reads one-shot and can't be changed in the app.
"""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.fixtures import DAY, at, make_scheduler, morning_sent, temp_dir
from thirties_core import agent_mode, assistant_choice
from thirties_core.astronomy import set_debug_time
from thirties_core.conversation import ConversationManager
from thirties_core.inference import MockInferenceEngine
from thirties_core.settings import Settings


class ChoiceCase(unittest.TestCase):

    def setUp(self) -> None:
        set_debug_time(at("10:20"))
        self.addCleanup(set_debug_time, None)
        env = patch.dict(os.environ, {agent_mode.AGENT_MODE_ENV: ""})
        env.start()
        self.addCleanup(env.stop)
        agent_mode.forget_choice()
        self.addCleanup(agent_mode.forget_choice)
        self.sched = make_scheduler()
        self.db = self.sched.state_db
        self.config = self.sched.config

    def store(self, **values) -> None:
        for key, value in values.items():
            Settings(self.db).set({"brain": "assistant.brain", "agent": agent_mode.SETTING}[key], value)
        agent_mode.forget_choice()

    def now(self) -> str:
        return assistant_choice.current(self.config, self.db)


class TestStoredSettingsReadAsOneChoice(ChoiceCase):

    def test_nothing_stored_is_gemini(self) -> None:
        self.assertEqual(self.now(), assistant_choice.FRONTIER)

    def test_gemini_with_agent_mode_on_is_one_shot(self) -> None:
        self.store(brain="frontier", agent=True)
        self.assertEqual(self.now(), assistant_choice.AGENT)

    def test_slm_is_thirties_own_assistant(self) -> None:
        self.store(brain="slm")
        self.assertEqual(self.now(), assistant_choice.SLM)

    def test_frontier_is_gemini(self) -> None:
        self.store(brain="frontier")
        self.assertEqual(self.now(), assistant_choice.FRONTIER)
        self.store(agent=False)
        self.assertEqual(self.now(), assistant_choice.FRONTIER)

    def test_the_brain_in_use_can_be_given(self) -> None:
        self.assertEqual(assistant_choice.current(self.config, self.db, brain="slm"), assistant_choice.SLM)
        self.assertEqual(assistant_choice.current(self.config, self.db, brain="pipeline"), assistant_choice.FRONTIER)


class TestPickingWritesTheSettings(ChoiceCase):

    def picked(self, choice: str) -> dict:
        assistant_choice.choose(choice, Settings(self.db).set)
        s = Settings(self.db)
        return {"brain": s.get("assistant.brain"), "agent": s.get(agent_mode.SETTING)}

    def test_each_choice(self) -> None:
        self.assertEqual(self.picked(assistant_choice.AGENT), {"brain": "frontier", "agent": True})
        self.assertTrue(agent_mode.is_on(self.config, self.db))  # no stale reading of the old setting
        self.assertEqual(self.picked(assistant_choice.SLM), {"brain": "slm", "agent": False})
        self.assertFalse(agent_mode.is_on(self.config, self.db))
        self.assertEqual(self.picked(assistant_choice.FRONTIER), {"brain": "frontier", "agent": False})
        for choice, _label in assistant_choice.CHOICES:  # every choice reads back as itself
            self.picked(choice)
            self.assertEqual(self.now(), choice)

    def test_an_unknown_choice_writes_nothing(self) -> None:
        with self.assertRaises(ValueError):
            assistant_choice.choose("cloud-steps", Settings(self.db).set)
        self.assertIsNone(Settings(self.db).get("assistant.brain"))


class TestHeldByTheEnvironment(ChoiceCase):

    def test_one_shot_while_the_environment_holds_it(self) -> None:
        self.store(brain="slm", agent=False)
        with patch.dict(os.environ, {agent_mode.AGENT_MODE_ENV: "1"}):
            self.assertTrue(assistant_choice.held())
            self.assertEqual(self.now(), assistant_choice.AGENT)
        self.assertFalse(assistant_choice.held())
        self.assertEqual(self.now(), assistant_choice.SLM)


class TestGemmaPickedIsGemmaUsed(ChoiceCase):

    def setUp(self) -> None:
        super().setUp()
        warm = patch.object(ConversationManager, "warm_in_background")  # never loads a model in unit tests
        warm.start()
        self.addCleanup(warm.stop)
        for where in ("thirties_core.brains.slm.runtime.find_model", "thirties_core.brains.slm.catalog.find_model"):
            missing = patch(where, return_value=None)  # no model downloaded on this device
            missing.start()
            self.addCleanup(missing.stop)
        morning_sent(self.db)
        plan, pending = self.sched.build_day_plan(DAY)
        self.engine = MockInferenceEngine()
        self.manager = ConversationManager(plan, [], pending, self.sched, inference_engine=self.engine,
                                           active_notes=[])

    def test_the_next_turn_goes_to_the_on_device_brain(self) -> None:
        self.assertEqual(self.manager.brain_name, "frontier")  # nothing chosen yet: Gemini
        assistant_choice.choose(assistant_choice.SLM, Settings(self.db).set)  # picked in Preferences
        self.manager.refresh()
        self.assertEqual(self.manager.brain_name, "slm")
        self.assertEqual(type(self.manager.brain).__name__, "SlmBrain")
        out = self.manager.send_user_message("show the plan")
        self.assertTrue(out.startswith("Gemma can't run yet:"), out)  # the model isn't downloaded here
        self.assertEqual(self.engine.call_history, [])  # Gemini wasn't asked

    def test_gemini_again_after_gemma(self) -> None:
        assistant_choice.choose(assistant_choice.SLM, Settings(self.db).set)
        self.manager.refresh()
        assistant_choice.choose(assistant_choice.FRONTIER, Settings(self.db).set)
        self.manager.refresh()
        self.assertEqual(type(self.manager.brain).__name__, "FrontierBrain")


class TestGemmaStandsInOnlyWhenChosen(ChoiceCase):
    """Backup paths follow the choice: the usage-limit fallback, the backend fallback and the list sorter use the
    installed on-device model only on a device set to it."""

    def installed(self):
        return patch("thirties_core.brains.slm.runtime.slm_unavailable_reason", return_value=None)

    def test_the_usage_limit_fallback(self) -> None:
        from thirties_core.fallback import device_brain_ready
        with self.installed():
            self.assertFalse(device_brain_ready(self.config, self.db))  # nothing chosen: Gemini
            self.store(brain="frontier", agent=True)
            self.assertFalse(device_brain_ready(self.config, self.db))
            self.store(brain="slm", agent=False)
            self.assertTrue(device_brain_ready(self.config, self.db))

    def test_the_list_sorter(self) -> None:
        from thirties_core.brains import list_sorter
        made = []
        with self.installed(), \
                patch("thirties_core.brains.slm.runtime.GemmaRuntime.shared", side_effect=lambda *_: made.append(1)), \
                patch("thirties_core.inference.GeminiSourcesEngine.is_available", return_value=False):
            list_sorter.list_sorter_for(self.config, self.db)
            self.assertEqual(made, [])  # on Gemini, with Gemini not set up: no Gemma sorter
            self.store(brain="slm")
            list_sorter.list_sorter_for(self.config, self.db)
            self.assertEqual(made, [1])

    def test_the_backend_fallback(self) -> None:
        from thirties_core import inference
        self.config.inference.backend = "antigravity"
        with patch.object(inference.AntigravityInferenceEngine, "is_available", return_value=False), \
                patch.object(inference.GeminiInferenceEngine, "is_available", return_value=False), \
                patch.object(inference.LiteRTInferenceEngine, "is_available", return_value=True):
            self.assertIsInstance(inference.get_inference_engine(self.config), inference.MockInferenceEngine)
            self.config.assistant.brain = "slm"  # chosen in config
            self.assertIsInstance(inference.get_inference_engine(self.config), inference.LiteRTInferenceEngine)


class TestTheMenuOffersTheSameThree(unittest.TestCase):

    def test_window_ui_assistant_section(self) -> None:
        ui = (Path(__file__).resolve().parent.parent / "src" / "window.ui").read_text(encoding="utf-8")
        menu = re.search(r'<menu id="primary_menu">.*?</menu>', ui, re.S).group(0)
        section = re.search(r'<section>\s*<attribute name="label"[^>]*>Assistant</attribute>(.*?)</section>',
                            menu, re.S)
        self.assertIsNotNone(section)
        items = re.findall(r'<attribute name="label"[^>]*>(.*?)</attribute>\s*'
                           r'<attribute name="action">win\.brain</attribute>\s*'
                           r'<attribute name="target">(.*?)</attribute>', section.group(1), re.S)
        self.assertEqual([(target, label.replace("&apos;", "'")) for label, target in items],
                         assistant_choice.CHOICES)


# --- Preferences → Assistant (GTK, a private session only) ---

from tests import test_gui as gui  # noqa: E402


@unittest.skipUnless(gui.GTK, "runs only inside the private GTK session")
class TestThePreferencesPulldown(unittest.TestCase):

    def setUp(self) -> None:
        from thirties_core.app_core import AppCore
        from thirties_core.config import ThirtiesConfig
        env = patch.dict(os.environ, {"XDG_DATA_HOME": temp_dir("thirties_gui_data_"), agent_mode.AGENT_MODE_ENV: ""})
        env.start()
        self.addCleanup(env.stop)
        agent_mode.forget_choice()
        self.addCleanup(agent_mode.forget_choice)
        self.core = AppCore(use_keyring=False, config=ThirtiesConfig())
        self.db = self.core.scheduler.state_db

    def group(self):
        return gui.settings_rows.brain_group(gui.settings_rows.SettingsContext(self.core))

    def labels(self, combo) -> list:
        model = combo.get_model()
        return [model.get_string(i) for i in range(model.get_n_items())]

    def test_one_pulldown_of_three_under_the_note(self) -> None:
        group = self.group()
        self.assertEqual(group.get_description(), gui.settings_rows.NOT_READY)
        combos = gui._rows_of_type(group, gui.Adw.ComboRow)
        self.assertEqual(len(combos), 1)
        self.assertEqual(combos[0].get_title(), gui.settings_rows.ASSISTANT_TITLE)
        self.assertEqual(self.labels(combos[0]), [label for _key, label in assistant_choice.CHOICES])
        self.assertEqual(combos[0].get_selected(), 1)  # nothing chosen: Gemini
        self.assertEqual(gui._rows_of_type(group, gui.Adw.SwitchRow), [])  # no separate switch
        self.assertFalse(group.gemma_row.get_visible())  # Gemma's download only while Gemma is chosen

    def test_no_agent_mode_switch_in_developer_options(self) -> None:
        group = gui.settings_rows.gemini_group(gui.settings_rows.SettingsContext(self.core))
        # the two Gemini sources, plus the agent demo's own switch and its shield switch (both off by default)
        self.assertEqual(len(gui._rows_of_type(group, gui.Adw.SwitchRow)), 4)

    def test_picking_each_writes_its_settings(self) -> None:
        group = self.group()
        s = self.core.settings
        group.combo.set_selected(2)
        self.assertEqual((s.get("assistant.brain"), s.get(agent_mode.SETTING)), ("frontier", True))
        self.assertTrue(agent_mode.is_on(self.core.config, self.db))
        self.assertIn(agent_mode.UNDO_COMMAND, group.note.get_label())
        self.assertTrue(group.note.get_visible())
        group.combo.set_selected(0)
        self.assertEqual((s.get("assistant.brain"), s.get(agent_mode.SETTING)), ("slm", False))
        self.assertFalse(agent_mode.is_on(self.core.config, self.db))
        self.assertTrue(group.gemma_row.get_visible())
        self.assertIn("download", group.gemma_row.get_subtitle())  # nothing downloaded in this session
        group.combo.set_selected(1)
        self.assertEqual((s.get("assistant.brain"), s.get(agent_mode.SETTING)), ("frontier", False))
        self.assertFalse(group.gemma_row.get_visible())
        self.assertNotIn(agent_mode.UNDO_COMMAND, group.note.get_label())
        self.assertEqual(self.group().combo.get_selected(), 1)  # opened again: as stored

    def test_a_stored_choice_shows(self) -> None:
        self.core.settings.set("assistant.brain", "slm")
        self.assertEqual(self.group().combo.get_selected(), 0)
        self.core.settings.set(agent_mode.SETTING, True)
        self.core.settings.set("assistant.brain", "frontier")
        agent_mode.forget_choice()
        self.assertEqual(self.group().combo.get_selected(), 2)

    def test_held_on_by_the_environment(self) -> None:
        self.core.settings.set("assistant.brain", "slm")
        with patch.dict(os.environ, {agent_mode.AGENT_MODE_ENV: "1"}):
            group = self.group()
            self.assertEqual(group.combo.get_selected(), 2)
            self.assertFalse(group.combo.get_sensitive())
            self.assertTrue(group.note.get_label().endswith(assistant_choice.HELD), group.note.get_label())
            group.combo.set_selected(0)  # can't be changed while it's held
            self.assertEqual(self.core.settings.get("assistant.brain"), "slm")
            self.assertIsNone(self.core.settings.get(agent_mode.SETTING))


if __name__ == "__main__":
    unittest.main()

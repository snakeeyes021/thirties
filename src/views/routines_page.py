"""Profile → Routines: everything that repeats, with steps or without.

Each row is one routine with the same settings: how often it repeats, its usual time and whether that's fixed, and
whether it's skipped. One with steps (a note with the routine role) also has its parts: which steps go together, the
usual time of each part, where a missed part goes. One without (lunch, dinner, the fish food) has its length, and is
added and removed here. Everything is read and changed through the core (thirties_core/routine_profile.py, over the
assistant's own set_routine), so what you set here is what the assistant sees, on every device.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from gi.repository import Adw, GLib, Gtk

from thirties_core import routine_profile as rp
from thirties_core.week import DAYS

DAY_NAMES = {"mon": "Mon", "tue": "Tue", "wed": "Wed", "thu": "Thu", "fri": "Fri", "sat": "Sat", "sun": "Sun"}


class RoutinesPage(Gtk.Stack):
    """``routines`` returns the assistant's RoutineTools (or None when there's no day loaded yet). Built when first
    shown, and again after every change."""

    def __init__(self, routines: Optional[Callable[[], Any]],
                 on_changed: Optional[Callable[[], None]] = None,
                 toast: Optional[Callable[[str], None]] = None) -> None:
        super().__init__()
        self.routines, self.on_changed, self.toast = routines, on_changed, toast
        self.routine_rows: Dict[str, Adw.ExpanderRow] = {}
        self.offer_rows: List[Adw.ActionRow] = []
        empty = Adw.StatusPage(icon_name="alarm-symbolic", title="Nothing Here Yet",
                               description="Open a day first: routines come from your notes with the routine role.")
        empty.add_css_class("compact")
        self.add_named(empty, "empty")
        self.page = Adw.PreferencesPage()
        self.add_named(self.page, "routines")
        self._groups: List[Adw.PreferencesGroup] = []
        self._built = False
        self.connect("map", lambda *_: self.reload() if not self._built else None)

    # --- helpers ---

    def _tools(self):
        return self.routines() if self.routines else None

    def _say(self, text: str) -> None:
        if self.toast and text:
            self.toast(text.split(". ")[0].rstrip(".") + ".")

    def _do(self, action: Callable[[], str]) -> bool:
        """Run a change through the core; a refusal (ToolError, ValueError) is shown, not raised."""
        try:
            self._say(action())
        except Exception as e:  # the tools' refusals are plain sentences
            self._say(str(e))
            return False
        if self.on_changed:
            self.on_changed()
        GLib.idle_add(lambda: self.reload() and False)
        return True

    # --- building ---

    def reload(self) -> None:
        self._built = True
        opened = {t for t, r in self.routine_rows.items() if r.get_expanded()}
        for group in self._groups:
            self.page.remove(group)
        self._groups, self.routine_rows, self.offer_rows = [], {}, []
        tools = self._tools()
        if tools is None or tools.db is None:
            self.set_visible_child_name("empty")
            return
        routines = rp.routine_rows(tools)
        group = Adw.PreferencesGroup(title="Routines")
        if not routines:
            group.add(Adw.ActionRow(title="No routines yet", subtitle="Mark a note of steps as a routine in Lists."))
        for row in routines:
            group.add(self._routine_row(row))
        group.add(self._new_row())
        self._offer(group)
        self._add(group)
        for title, r in self.routine_rows.items():
            r.set_expanded(title in opened)  # a change rebuilds the page: what was open stays open
        self.set_visible_child_name("routines")

    def _add(self, group: Adw.PreferencesGroup) -> None:
        self.page.add(group)
        self._groups.append(group)

    # --- a routine ---

    def _routine_row(self, row: Dict[str, Any]) -> Adw.ExpanderRow:
        title = row["title"]
        exp = Adw.ExpanderRow(title=title, subtitle=rp.summary(row))
        exp.routine = row
        self._repeat_rows(exp, row["repeat"], lambda kind, n, days: self._do(
            lambda: rp.save_own(self._tools(), title, repeat=rp.repeat_text(kind, n, days)) if row["own"]
            else rp.save_repeat(self._tools(), title, kind, n, days)))
        if row["own"]:
            self._own_rows(exp, row)
        else:
            self._step_rows(exp, row)
        if row["skip"]:
            skip = Adw.ActionRow(title=row["skip"])
            resume = Gtk.Button(label="Resume", valign=Gtk.Align.CENTER)
            resume.connect("clicked", lambda _b: self._do(lambda: rp.resume(self._tools(), title)))
            skip.add_suffix(resume)
            exp.add_row(skip)
            exp.resume_button = resume
        if row["own"]:
            self._remove_row(exp, title)
        self.routine_rows[title] = exp
        return exp

    def _repeat_rows(self, exp: Adw.ExpanderRow, repeat: Dict[str, Any],
                     save: Optional[Callable[[str, int, List[str]], Any]]) -> Callable[[], tuple]:
        """How often it repeats: the choice, with the number of days or the weekdays under it when it takes them.
        ``save`` gets every change (None: whoever built the rows reads them, with what this returns)."""
        kinds = [k for k, _ in rp.REPEAT_KINDS]
        choice = Adw.ComboRow(title="Repeats", model=Gtk.StringList.new([label for _, label in rp.REPEAT_KINDS]))
        choice.set_selected(kinds.index(repeat["kind"]) if repeat["kind"] in kinds else 0)
        every = Adw.SpinRow.new_with_range(2, 60, 1)
        every.set_title("Every how many days")
        every.set_value(repeat["n"])
        days_row = Adw.ActionRow(title="On")
        day_box = Gtk.Box(valign=Gtk.Align.CENTER)
        day_box.add_css_class("linked")
        day_buttons = {}
        for d in DAYS:
            b = Gtk.ToggleButton(label=DAY_NAMES[d], active=d in repeat["days"])
            day_box.append(b)
            day_buttons[d] = b
        days_row.add_suffix(day_box)

        def read() -> tuple:
            return (kinds[choice.get_selected()], int(every.get_value()),
                    [d for d, b in day_buttons.items() if b.get_active()])

        def changed(*_a) -> None:
            kind, n, days = read()
            every.set_visible(kind == "days")
            days_row.set_visible(kind == "weekdays")
            if save is None or (kind == "weekdays" and not days) or (kind, n, days) == (
                    repeat["kind"], repeat["n"], repeat["days"]):
                return  # nothing new, or it waits for a day to be picked
            save(kind, n, days)
        changed()
        choice.connect("notify::selected", changed)
        every.connect("notify::value", changed)
        for b in day_buttons.values():
            b.connect("toggled", changed)
        exp.repeat_row, exp.every_row, exp.day_buttons = choice, every, day_buttons
        for r in (choice, every, days_row):
            exp.add_row(r)
        return read

    @staticmethod
    def _fixed_row(exp: Adw.ExpanderRow, row: Dict[str, Any]) -> Adw.SwitchRow:
        fixed = Adw.SwitchRow(title="Fixed", subtitle="Keeps its exact time and never slides", active=row["fixed"])
        exp.add_row(fixed)
        exp.fixed_row = fixed
        return fixed

    # --- one with steps ---

    def _step_rows(self, exp: Adw.ExpanderRow, row: Dict[str, Any]) -> None:
        """How fixed its times are, and its parts: which steps go together, when, and where a missed one goes."""
        title = row["title"]
        self._fixed_row(exp, row).connect("notify::active", lambda r, _p: self._do(
            lambda: rp.save_fixed(self._tools(), title, r.get_active())))
        source = Adw.ActionRow(title="Placement", subtitle=row["placement_text"])
        source.add_css_class("property")
        exp.add_row(source)
        exp.part_rows = []
        parts = row["parts"] or [{"items": list(row["steps"]), "time": "", "fallback": ""}]
        for i, part in enumerate(parts):
            exp.part_rows.append(self._part_rows(exp, i, part))
        add_part = Adw.ButtonRow(title="Add a part", start_icon_name="list-add-symbolic")
        add_part.connect("activated", lambda _b: self._save_parts(exp, extra=True))
        exp.add_row(add_part)

    def _part_rows(self, exp: Adw.ExpanderRow, i: int, part: Dict[str, Any]) -> Dict[str, Adw.EntryRow]:
        """A part: its steps (together in one thirty), its usual time, and where it goes if missed."""
        steps = Adw.EntryRow(title=f"Part {i + 1}: steps, separated by commas", text=", ".join(part["items"]),
                             show_apply_button=True)
        time = Adw.EntryRow(title=f"Part {i + 1}: usual time", text=part["time"], show_apply_button=True)
        fallback = Adw.EntryRow(title=f"Part {i + 1}: if it's missed (e.g. after work)", text=part["fallback"],
                                show_apply_button=True)
        remove = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Remove this part")
        remove.add_css_class("flat")
        steps.add_suffix(remove)
        rows = {"steps": steps, "time": time, "fallback": fallback}
        for r in rows.values():
            r.connect("apply", lambda _r: self._save_parts(exp))
            exp.add_row(r)
        remove.connect("clicked", lambda _b: self._save_parts(exp, drop=i))
        return rows

    def _save_parts(self, exp: Adw.ExpanderRow, drop: Optional[int] = None, extra: bool = False) -> None:
        parts = []
        for k, rows in enumerate(exp.part_rows):
            if k == drop:
                continue
            parts.append({"items": [s for s in rows["steps"].get_text().split(",")],
                          "time": rows["time"].get_text().strip(), "fallback": rows["fallback"].get_text()})
        if extra:  # a new part: the routine's steps not in any part yet, at the thirty after the last one
            placed = {i.strip().lower() for p in parts for i in p["items"]}
            rest = [s for s in exp.routine["steps"] if s.lower() not in placed]
            if not rest:
                self._say("Every step is in a part already: take some out of a part first.")
                return
            parts.append({"items": rest, "time": "", "fallback": ""})
            exp.part_rows.append(self._part_rows(exp, len(exp.part_rows), parts[-1]))
            return  # saved once it has a time
        if not any(p["time"] for p in parts):
            self._say("Give each part a usual time.")
            return
        title = exp.routine["title"]
        self._do(lambda: rp.save_placement(self._tools(), title, parts))

    # --- one without steps ---

    def _own_fields(self, exp: Adw.ExpanderRow, row: Dict[str, Any]) -> Dict[str, Any]:
        """Its usual time and length; how fixed its time is comes with every routine (_fixed_row)."""
        time = Adw.EntryRow(title="Usual time (e.g. 5:00 PM or after Lunch)", show_apply_button=True,
                            text=row["parts"][0]["time"] if row["parts"] else "")
        minutes = Adw.SpinRow.new_with_range(5, 240, 5)
        minutes.set_title("Minutes")
        minutes.set_value(row["minutes"])
        for r in (time, minutes):
            exp.add_row(r)
        return {"time": time, "minutes": minutes, "fixed": self._fixed_row(exp, row)}

    def _own_rows(self, exp: Adw.ExpanderRow, row: Dict[str, Any]) -> None:
        title = row["title"]
        fields = self._own_fields(exp, row)
        fields["time"].connect("apply", lambda r: self._do(
            lambda: rp.save_own(self._tools(), title, time=r.get_text().strip())))
        fields["minutes"].connect("notify::value", lambda r, _p: self._do(
            lambda: rp.save_own(self._tools(), title, minutes=int(r.get_value()))))
        fields["fixed"].connect("notify::active", lambda r, _p: self._do(
            lambda: rp.save_own(self._tools(), title, fixed=r.get_active())))
        exp.fields = fields

    def _remove_row(self, exp: Adw.ExpanderRow, title: str) -> None:
        remove = Adw.ButtonRow(title="Remove", start_icon_name="user-trash-symbolic")
        remove.add_css_class("destructive-action")
        remove.connect("activated", lambda _b: self._do(lambda: rp.remove(self._tools(), title)))
        exp.add_row(remove)
        exp.remove_row = remove

    def _new_row(self) -> Adw.ExpanderRow:
        exp = Adw.ExpanderRow(title="Add a routine")
        name = Adw.EntryRow(title="What it is (e.g. Fish food)")
        exp.add_row(name)
        read = self._repeat_rows(exp, {"kind": "day", "n": 2, "days": []}, None)
        fields = self._own_fields(exp, {"parts": [], "minutes": 30, "fixed": False})
        add = Adw.ButtonRow(title="Add", start_icon_name="list-add-symbolic")
        add.add_css_class("suggested-action")

        def on_add(_b) -> None:
            title, time = name.get_text().strip(), fields["time"].get_text().strip()
            kind, n, days = read()
            if not title or (not time and kind != "asked"):
                self._say("Give it a name and a usual time.")
                return
            self._do(lambda: rp.add(self._tools(), title, time, int(fields["minutes"].get_value()),
                                    fields["fixed"].get_active(), rp.repeat_text(kind, n, days)))
        add.connect("activated", on_add)
        exp.add_row(add)
        exp.name_row, exp.fields, exp.add_row_button = name, fields, add
        self.new_routine = exp
        return exp

    def _offer(self, group: Adw.PreferencesGroup) -> None:
        """Lunch and dinner, when they aren't on, to add again."""
        offer = Gtk.Button(label="Offer the defaults again", valign=Gtk.Align.CENTER)
        offer.add_css_class("flat")
        group.set_header_suffix(offer)
        self.offer_button = offer

        def show_offers(_b) -> None:
            for r in self.offer_rows:
                group.remove(r)
            self.offer_rows.clear()
            found = rp.default_offers(self._tools())
            if not found:
                self._say("Lunch and dinner are on already.")
            for o in found:
                r = Adw.ActionRow(title=o["title"], subtitle=f"Every day · {o['time']} · {rp.length_text(o['minutes'])}")
                add = Gtk.Button(label="Add", valign=Gtk.Align.CENTER)
                add.add_css_class("suggested-action")
                add.connect("clicked", lambda _b, o=o: self._do(
                    lambda: rp.add(self._tools(), o["title"], o["time"], o["minutes"])))
                r.add_suffix(add)
                group.add(r)
                self.offer_rows.append(r)
        offer.connect("clicked", show_offers)

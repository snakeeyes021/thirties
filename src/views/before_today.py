"""The Agenda's "Before today" tab: what's left from earlier days, and what Thirties proposes for it.
It acts on the same records as the chat (thirties_core/before_today.py) through leftover_action (for Accept,
Decide -> future day/horizon, Done, Drop, and Archive Undrop) and a silent background assistant directive for
Decide -> Today (chat stays closed). Nothing is ever deleted.

Rows look like the Today tab's: a card per row, with its time or proposed horizon in the left column. Each active
leftover row has two linked pill pairs separated by a gap: [Accept | Decide] and [Done | Drop]. On a wide page they
sit beside the title; on a narrow one (a phone) they wrap underneath it so the title always keeps the row's width.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional

from gi.repository import Adw, GLib, Gtk

from thirties_core.clock import format_clock
from thirties_core.titles import title_of
from thirties.views import busy
from thirties.views.agenda import GUTTER, assistant_available, short_clock

# copy-madlibs T3-027 to T3-038 (button labels, section titles and hints, empty state)
KEEP_TITLE, KEEP_HINT = "Keep", ""
DROP_TITLE, DROP_HINT = "Drop", "Proposed. Applied by itself after today unless you say otherwise."
RESTORE_TITLE = "Taken off your lists earlier"
RESTORE_HINT = "Put any of these back on their lists?"
RESTORE_PUT_BACK, RESTORE_LEAVE, RESTORE_LEAVE_ALL = "Put back", "Leave off", "Leave all off"
ARCHIVE_TITLE, ARCHIVE_HINT = "Archive", ""
EMPTY = "Nothing left from before."
ASK_TITLE = "Still want these?"
ASK_HINT = "Missed several days running, so Thirties stopped offering them. Asked once."
ASK_LABELS = {"keep": "Keep for this week", "park": "Park for later", "drop": "Drop", "break": "Break It Down"}
# put off several times (break_down.py): break it into smaller pieces, or keep it as it is
OFFER_TITLE = "Put off several times"
OFFER_HINT = "Smaller pieces can be easier to start."
OFFER_LABELS = {"break": "Break It Down", "keep": "Keep as It Is"}
BROKEN_NOTE = "{title} stays off the plan until it has pieces. Send the message in the chat for a few first steps."
BREAK_ASK = "Help me break {title} into a few small first steps."  # written in the chat box, for the user to send
LABELS = {"accept": "Accept", "decide": "Decide", "done": "Done", "drop": "Drop", "keep": "Keep", "undrop": "Undrop"}
DECIDE_PRESETS = (
    ("today", "Today"),
    ("tomorrow", "Tomorrow"),
    ("later this week", "Later this week"),
    ("next week", "Next week"),
)
PICK_A_DAY_LABEL = "Pick a day…"


def decide_today_directive(title: str) -> str:
    """Silent directive when the user picks Decide -> Today on a Before today row."""
    clean = str(title).strip()
    return (
        f'UI action: Fit "{clean}" (from Before today) onto today\'s schedule '
        "at the best available slot, shifting flexible blocks if needed and linking its home list if present. "
        "Apply directly; reply with one brief line stating the chosen time."
    )


def decide_today_done_notice(manager, title: str) -> str:
    """Deterministic confirmation toast read from the updated plan (never raw model text)."""
    clean = str(title or "").strip()
    tools = getattr(manager, "tools", None) if manager is not None else None
    if tools is not None:
        from thirties_core.if_time import on_plan_today
        span = on_plan_today(tools, clean)
        if span is not None:
            return f'Scheduled "{clean}" for {format_clock(span.start_dt)}.'
    return f'Updated plan for "{clean}".'


def request_decide_today(
    title: str,
    manager,
    config,
    run_async: Callable[..., None],
    notify: Callable[[str], None],
    *,
    is_busy: bool = False,
) -> bool:
    """Dispatch Before today -> Decide -> Today as a silent background directive (chat stays closed)."""
    clean = str(title or "").strip()
    if manager is None or not clean:
        return False
    if is_busy:
        notify("Wait for the current action to finish.")
        return False
    ok, why = assistant_available(manager, config)
    if not ok:
        notify(f"Unable to schedule: {why}" if why else "Unable to schedule: assistant unavailable.")
        return False
    run_async(
        decide_today_directive(clean),
        f'Scheduling "{clean}"…',
        lambda m: decide_today_done_notice(m, clean),
        settle_leftover=clean,
    )
    return True


class BeforeTodayPage(Gtk.ScrolledWindow):

    NARROW_BELOW = 560  # px of the page's width: under this, a row's buttons go under its title

    def __init__(self) -> None:
        super().__init__(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.rows_provider: Optional[Callable[[], Dict[str, Any]]] = None
        self.run_tool: Optional[Callable[[str, Dict[str, Any]], str]] = None
        self.on_notice: Optional[Callable[[str], None]] = None
        # Decide -> Today: fit the leftover onto today's schedule silently via the assistant (title -> None)
        self.on_decide_today: Optional[Callable[[str], None]] = None
        self.today_provider: Optional[Callable[[], date]] = None
        # the put-off offers to break an item down: [{"task_id", "title", ...}] (break_down.open_offers); None where
        # breaking down isn't built in
        self.offers_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None
        # after "Break it down": the window asks the assistant for first steps (title -> None)
        self.on_break: Optional[Callable[[str], None]] = None
        self.page = Adw.PreferencesPage()
        self.set_child(self.page)
        self.groups: Dict[str, Adw.PreferencesGroup] = {}
        self.buttons: Dict[tuple, Gtk.Widget] = {}  # (title, action) -> its button (tests reach it here)
        self.decide_menus: Dict[str, Dict[str, Any]] = {}  # title -> popover/preset/calendar widgets for tests
        self.narrow = False  # laid out for a narrow page (set from the page's own width)
        self._relayout_id = 0
        self.busy: Optional[tuple] = None  # ("decide", title, button) while it's being scheduled (set_busy)
        self.pressed = "decide"  # which of a row's buttons last asked for today: "accept" or "decide"

    def set_busy(self, key: Optional[tuple]) -> None:
        self.busy = key
        self._show_busy()

    def _show_busy(self) -> None:
        for (*name, action), button in self.buttons.items():
            if len(name) == 1 and action in ("accept", "decide"):
                busy.show(button, self.busy == ("decide", name[0].strip(), action))

    def do_size_allocate(self, width: int, height: int, baseline: int) -> None:
        Gtk.ScrolledWindow.do_size_allocate(self, width, height, baseline)
        narrow = width < self.NARROW_BELOW
        if narrow != self.narrow:
            self.narrow = narrow
            if not self._relayout_id:  # never rebuilt during a layout: once it's done
                self._relayout_id = GLib.idle_add(self._relayout)

    def _relayout(self) -> bool:
        self._relayout_id = 0
        self.refresh()
        return False

    def _with_buttons(self, row: Adw.ActionRow, buttons: List[Gtk.Widget], *, spacing: int = 4) -> Optional[Gtk.ListBoxRow]:
        """The buttons (or linked button groups) beside the row's title (wide), or on a line of their own under it
        (narrow): then that line is returned, to go right after the row."""
        if not self.narrow:
            if spacing > 0 and len(buttons) > 1:
                holder = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=spacing, valign=Gtk.Align.CENTER)
                for b in buttons:
                    holder.append(b)
                row.add_suffix(holder)
            else:
                for b in buttons:
                    row.add_suffix(b)
            return None
        line = Adw.WrapBox(child_spacing=spacing, line_spacing=6, margin_start=10, margin_end=10, margin_top=2,
                           margin_bottom=6)
        for b in buttons:
            line.append(b)
        return Gtk.ListBoxRow(child=line, activatable=False, selectable=False)

    def _card(self, *rows: Optional[Gtk.Widget]) -> Gtk.ListBox:
        card = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, hexpand=True)
        card.add_css_class("boxed-list")
        for r in rows:
            if r is not None:
                card.append(r)
        return card

    def _group(self, key: str, title: str, description: str = "") -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=title, description=description)
        self.page.add(group)
        self.groups[key] = group
        return group

    def refresh(self) -> None:
        self._build()
        self._show_busy()

    def _build(self) -> None:
        for group in self.groups.values():
            self.page.remove(group)
        self.groups, self.buttons, self.decide_menus = {}, {}, {}
        try:
            data = self.rows_provider() if self.rows_provider else {}
        except Exception:  # never in the way of the rest of the window
            data = {}
        keep, drop, archive = data.get("keep") or [], data.get("drop") or [], data.get("archive") or []
        restore = data.get("restore") or []
        ask = data.get("ask") or []
        try:
            offers = (self.offers_provider() or []) if self.offers_provider else []
        except Exception:
            offers = []
        choices = ("keep", "park", "drop") + (("break",) if self.offers_provider is not None else ())
        if ask:  # the one question about what's been missed several days running (backoff.py)
            group = self._group("ask", ASK_TITLE, ASK_HINT)
            for r in ask:  # the title and why on top, the choices on a line of their own under them
                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=10, margin_bottom=8,
                              margin_start=12, margin_end=12)
                title = Gtk.Label(label=r.get("label") or title_of(r["title"]), xalign=0, wrap=True)
                box.append(title)
                if r.get("why"):
                    why = Gtk.Label(label=r["why"], xalign=0)
                    why.add_css_class("caption")
                    why.add_css_class("dim-label")
                    box.append(why)
                wrap = Adw.WrapBox(child_spacing=4, line_spacing=4, margin_top=4)
                for choice in choices:
                    b = Gtk.Button(label=ASK_LABELS[choice], valign=Gtk.Align.CENTER)
                    b.add_css_class("flat")
                    b.connect("clicked", lambda _b, t=r["title"], c=choice: self._answer(t, c))
                    self.buttons[("still", r["title"], choice)] = b
                    wrap.append(b)
                box.append(wrap)
                card = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
                card.add_css_class("boxed-list")
                card.append(Gtk.ListBoxRow(child=box, activatable=False))
                group.add(card)
        if offers:  # put off several times: break it down, or keep it as it is (each asked once)
            group = self._group("offers", OFFER_TITLE, OFFER_HINT)
            for o in offers:
                row = Adw.ActionRow(title=GLib.markup_escape_text(title_of(o["title"])))
                buttons = []
                for choice in ("break", "keep"):
                    b = Gtk.Button(label=OFFER_LABELS[choice], valign=Gtk.Align.CENTER)
                    b.add_css_class("flat")
                    b.connect("clicked", lambda _b, t=o["title"], c=choice: self._answer(t, c))
                    self.buttons[("offer", o["title"], choice)] = b
                    buttons.append(b)
                line = self._with_buttons(row, buttons)
                group.add(row if line is None else self._card(row, line))
        if restore:  # shown once: items taken off their lists earlier, each can go back
            group = self._group("restore", RESTORE_TITLE, RESTORE_HINT)
            for title in restore:
                row = Adw.ActionRow(title=GLib.markup_escape_text(title_of(title)))
                buttons = []
                for put_back, label in ((True, RESTORE_PUT_BACK), (False, RESTORE_LEAVE)):
                    b = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
                    b.add_css_class("flat")
                    b.connect("clicked", lambda _b, t=title, p=put_back: self._restore(p, t))
                    self.buttons[("restore", title, "put_back" if put_back else "leave")] = b
                    buttons.append(b)
                line = self._with_buttons(row, buttons)
                group.add(row if line is None else self._card(row, line))
            leave_all = Gtk.Button(label=RESTORE_LEAVE_ALL, halign=Gtk.Align.END, margin_top=6)
            leave_all.connect("clicked", lambda _b: self._restore(False))
            self.buttons[("restore", "leave_all")] = leave_all
            group.add(leave_all)
        if not keep and not drop and not archive and not restore and not ask and not offers:
            self._group("empty", "").add(Adw.ActionRow(title=EMPTY))
            return
        if keep:
            group = self._group("keep", KEEP_TITLE, KEEP_HINT)
            self._add_rows(group, [(self._when(r), self._leftover_row(r)) for r in keep])
        if drop:
            group = self._group("drop", DROP_TITLE, DROP_HINT)
            self._add_rows(group, [(self._when(r), self._leftover_row(r)) for r in drop])
        if archive:
            group = self._group("archive", ARCHIVE_TITLE, ARCHIVE_HINT)
            for day, rows in archive:
                expander = Adw.ExpanderRow(title=_day_text(day), subtitle=str(len(rows)))
                for r in rows:
                    for part in self._row(r, ("undrop",)):
                        if part is not None:
                            expander.add_row(part)
                group.add(expander)

    @staticmethod
    def _when(r: Dict[str, Any]) -> str:
        at = r.get("at")
        return short_clock(at) if isinstance(at, datetime) else (r.get("when") or "")

    def _today(self) -> date:
        if self.today_provider is not None:
            try:
                return self.today_provider()
            except Exception:
                pass
        return date.today()

    def _leftover_row(self, r: Dict[str, Any]) -> tuple:
        """Uniform Before today leftover row: [Accept | Decide ▾]  [Done | Drop] as two linked pill pairs."""
        title = r["title"]
        row = Adw.ActionRow(title=GLib.markup_escape_text(r.get("label") or title_of(title)),
                            subtitle=GLib.markup_escape_text(r.get("why") or ""))

        # Pill 1: Accept | Decide ▾
        pill_plan = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, valign=Gtk.Align.CENTER)
        pill_plan.add_css_class("linked")
        pill_plan.add_css_class("before-pill")

        accept_btn = Gtk.Button(label=LABELS["accept"], valign=Gtk.Align.CENTER)
        proposes_unplaced_today = (r.get("at") is None and str(r.get("when") or "").strip().lower() == "today")
        if proposes_unplaced_today:
            accept_btn.connect("clicked", lambda _b, t=title: self._decide_today(t, "accept"))
        else:
            accept_btn.connect("clicked", lambda _b, t=title: self._act(t, "accept"))
        self.buttons[(title, "accept")] = accept_btn

        decide_btn, decide_refs = self._build_decide_button(title)
        self.buttons[(title, "decide")] = decide_btn
        self.decide_menus[title] = decide_refs

        pill_plan.append(accept_btn)
        pill_plan.append(decide_btn)

        # Pill 2: Done | Drop
        pill_close = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, valign=Gtk.Align.CENTER)
        pill_close.add_css_class("linked")
        pill_close.add_css_class("before-pill")

        done_btn = Gtk.Button(label=LABELS["done"], valign=Gtk.Align.CENTER)
        done_btn.connect("clicked", lambda _b, t=title: self._act(t, "done"))
        self.buttons[(title, "done")] = done_btn

        drop_btn = Gtk.Button(label=LABELS["drop"], valign=Gtk.Align.CENTER)
        drop_btn.connect("clicked", lambda _b, t=title: self._act(t, "drop"))
        self.buttons[(title, "drop")] = drop_btn

        pill_close.append(done_btn)
        pill_close.append(drop_btn)

        return row, self._with_buttons(row, [pill_plan, pill_close], spacing=10)

    def _build_decide_button(self, title: str) -> tuple:
        """Construct the Decide dropdown button and its horizon/calendar popover."""
        decide_btn = Gtk.MenuButton(label=LABELS["decide"], valign=Gtk.Align.CENTER, always_show_arrow=True)
        pop = Gtk.Popover()
        stack = Gtk.Stack(hhomogeneous=False, vhomogeneous=False)
        stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)

        # Page 1: presets + Pick a day…
        presets_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        refs: Dict[str, Any] = {"popover": pop, "stack": stack, "presets": {}}
        for key, label in DECIDE_PRESETS:
            item_btn = Gtk.Button(label=label, halign=Gtk.Align.FILL)
            item_btn.add_css_class("flat")
            child = item_btn.get_child()
            if isinstance(child, Gtk.Label):
                child.set_xalign(0)
            if key == "today":
                item_btn.connect("clicked", lambda _b, t=title, p=pop: (p.popdown(), self._decide_today(t)))
            else:
                item_btn.connect("clicked", lambda _b, t=title, w=key, p=pop: (p.popdown(), self._decide_when(t, w)))
            presets_box.append(item_btn)
            refs["presets"][key] = item_btn

        presets_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL, margin_top=2, margin_bottom=2))

        pick_btn = Gtk.Button(label=PICK_A_DAY_LABEL, halign=Gtk.Align.FILL)
        pick_btn.add_css_class("flat")
        pchild = pick_btn.get_child()
        if isinstance(pchild, Gtk.Label):
            pchild.set_xalign(0)
        presets_box.append(pick_btn)
        refs["pick_day"] = pick_btn

        # Page 2: inline Gtk.Calendar for picking a specific date
        cal_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        cal_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        back_btn = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Back")
        back_btn.add_css_class("flat")
        back_btn.connect("clicked", lambda _b, s=stack: s.set_visible_child_name("presets"))
        cal_title = Gtk.Label(label="Pick a day", hexpand=True, xalign=0)
        cal_title.add_css_class("heading")
        cal_hdr.append(back_btn)
        cal_hdr.append(cal_title)
        cal_box.append(cal_hdr)

        cal = Gtk.Calendar()
        cal_ready = {"active": False}

        def open_calendar(_b) -> None:
            cal_ready["active"] = False
            today = self._today()
            gdt = GLib.DateTime.new_local(today.year, today.month, today.day, 0, 0, 0)
            if gdt is not None:
                cal.select_day(gdt)
            cal_ready["active"] = True
            stack.set_visible_child_name("calendar")

        def on_day_selected(calendar: Gtk.Calendar) -> None:
            if not cal_ready["active"]:
                return
            cal_ready["active"] = False
            gdt = calendar.get_date()
            picked = date(gdt.get_year(), gdt.get_month(), gdt.get_day_of_month())
            pop.popdown()
            if picked <= self._today():
                self._decide_today(title)
            else:
                self._decide_when(title, picked.isoformat())

        pick_btn.connect("clicked", open_calendar)
        cal.connect("day-selected", on_day_selected)
        cal_box.append(cal)
        refs["calendar"] = cal
        refs["back"] = back_btn

        stack.add_named(presets_box, "presets")
        stack.add_named(cal_box, "calendar")
        stack.set_visible_child_name("presets")

        def on_closed(_p) -> None:
            cal_ready["active"] = False
            stack.set_visible_child_name("presets")

        pop.connect("closed", on_closed)
        pop.set_child(stack)
        decide_btn.set_popover(pop)
        return decide_btn, refs

    def _decide_today(self, title: str, pressed: str = "decide") -> None:
        self.pressed = pressed
        if self.on_decide_today is not None:
            self.on_decide_today(title)
            return
        self._decide_when(title, "today")

    def _decide_when(self, title: str, when: str) -> None:
        out = self.run_tool("leftover_action", {"item": title, "action": "keep", "when": when}) if self.run_tool else ""
        if out and self.on_notice:
            self.on_notice(out)
        self.refresh()

    def _row(self, r: Dict[str, Any], actions: tuple) -> tuple:
        """(the item's row, the line of its buttons under it on a narrow page, else None)."""
        row = Adw.ActionRow(title=GLib.markup_escape_text(r.get("label") or title_of(r["title"])),  # actions: the item
                            subtitle=GLib.markup_escape_text(r.get("why") or ""))
        buttons = []
        for action in actions:
            b = Gtk.Button(label=LABELS[action], valign=Gtk.Align.CENTER)
            b.add_css_class("flat")
            b.connect("clicked", lambda _b, t=r["title"], a=action: self._act(t, a))
            self.buttons[(r["title"], action)] = b
            buttons.append(b)
        return row, self._with_buttons(row, buttons)

    def _restore(self, put_back: bool, item: str = "") -> None:
        args = {"put_back": put_back, **({"item": item} if item else {})}
        out = self.run_tool("restore_old_drops", args) if self.run_tool else ""
        if out and self.on_notice:
            self.on_notice(out)
        self.refresh()

    def _answer(self, title: str, choice: str) -> None:
        out = self.run_tool("still_want", {"item": title, "choice": choice}) if self.run_tool else ""
        if choice == "break":  # its result is for the assistant (what to propose next), not for reading here
            if out and not out.startswith("NOT_DONE"):
                if self.on_notice:
                    self.on_notice(BROKEN_NOTE.format(title=title_of(title)))
                if self.on_break:
                    self.on_break(title)
        elif out and self.on_notice:
            self.on_notice(out)
        self.refresh()

    def _act(self, title: str, action: str) -> None:
        out = self.run_tool("leftover_action", {"item": title, "action": action}) if self.run_tool else ""
        if out and self.on_notice:
            self.on_notice(out)
        self.refresh()

    def _add_rows(self, group: Adw.PreferencesGroup, entries: List[tuple]) -> None:
        """(left-column text, (row, its button line or None)) as the Today tab lays them out: one card per row, the
        text on the left."""
        for when, (row, line) in entries:
            box = Gtk.Box(spacing=10, margin_bottom=6)
            box.add_css_class("agenda-block")
            label = Gtk.Label(label=when, xalign=1, yalign=0, margin_top=15, wrap=True, justify=Gtk.Justification.RIGHT)
            label.set_size_request(GUTTER, -1)
            label.set_max_width_chars(9)
            label.add_css_class("caption-heading")
            label.add_css_class("dim-label")
            box.append(label)
            box.append(self._card(row, line))
            box.when_text, box.rows = when, [row]  # read by the tests
            group.add(box)


def _day_text(day: str) -> str:
    try:
        return date.fromisoformat(day).strftime("%a %b %-d")
    except ValueError:
        return day

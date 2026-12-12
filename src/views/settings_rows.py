"""Preference groups shared by the first-run setup and the Preferences dialog.

Every change is saved at once (GNOME's instant-apply style) and, after a short
pause, applied to the running app through ``AppCore.reload``.
"""

import random
import threading
from datetime import datetime, time as dtime

from gi.repository import Adw, GLib, Gtk

from thirties_core.clock import format_clock
from thirties_core.config import load_config

DAY_NAMES = [("mon", "M"), ("tue", "T"), ("wed", "W"), ("thu", "T"), ("fri", "F"), ("sat", "S"), ("sun", "S")]
TIMES = [format_clock(datetime.combine(datetime.today(), dtime(i // 2, 30 * (i % 2)))) for i in range(48)]


class SettingsContext:
    def __init__(self, core, toaster=None, app=None, parent=None):
        self.core = core
        self.s = core.settings
        self.toaster = toaster
        self.app = app
        self.parent = parent
        self._pending = 0

    def get(self, key, default=None):
        return self.s.get(key, default)

    def set(self, key, value):
        self.s.set(key, value)
        if self._pending:
            GLib.source_remove(self._pending)
        self._pending = GLib.timeout_add(700, self._apply)

    def _apply(self):
        self._pending = 0
        self.core.reload()
        return False

    def flush(self):
        if self._pending:
            GLib.source_remove(self._pending)
            self._apply()

    def config(self):
        """A fresh config with the current settings, for checks."""
        return self.s.apply(load_config())

    def toast(self, text):
        if self.toaster is not None:
            self.toaster.add_toast(Adw.Toast(title=text, timeout=3))

    @staticmethod
    def run_async(fn, done):
        def work():
            try:
                result, error = fn(), None
            except Exception as e:  # shown to the user by ``done``
                result, error = None, e
            GLib.idle_add(lambda: done(result, error) and False)
        threading.Thread(target=work, daemon=True).start()


def save_as_you_type(row, save, delay=600):
    """Entry rows save after a pause in typing and when they lose focus; no ✓ to press."""
    pending = {"id": 0}

    def fire():
        pending["id"] = 0
        save(row.get_text().strip())
        return False

    def changed(*_):
        if pending["id"]:
            GLib.source_remove(pending["id"])
        pending["id"] = GLib.timeout_add(delay, fire)

    def left(*_):
        if pending["id"]:
            GLib.source_remove(pending["id"])
            fire()
    row.connect("changed", changed)
    focus = Gtk.EventControllerFocus()
    focus.connect("leave", left)
    row.add_controller(focus)


def _time_row(title, index):
    row = Adw.ComboRow(title=title, model=Gtk.StringList.new(TIMES))
    row.set_selected(index % 48)
    return row


def _label(text, css=("dim-label",)):
    lbl = Gtk.Label(label=text, wrap=True, xalign=0)
    for c in css:
        lbl.add_css_class(c)
    return lbl


# --- where and when ---

def location_group(ctx: SettingsContext) -> Adw.PreferencesGroup:
    group = Adw.PreferencesGroup(title="Location",
                                 description="Sunrise and sunset shape your day, so Thirties needs to know roughly where you are.")
    cfg = ctx.config()
    current = Adw.ActionRow(title="Current location")
    current.set_subtitle(cfg.general.place_name or f"{cfg.general.latitude:.3f}, {cfg.general.longitude:.3f}"
                         if ctx.s.is_set("general.latitude") else "Not set yet")
    detect = Gtk.Button(label="Detect", valign=Gtk.Align.CENTER)
    current.add_suffix(detect)
    group.add(current)
    search = Adw.EntryRow(title="Search for a city", show_apply_button=True)
    group.add(search)
    results = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
    results.add_css_class("boxed-list")
    results.set_visible(False)
    results.set_margin_top(6)
    group.add(results)

    def use(name, lat, lon):
        from thirties_core.location import system_timezone
        ctx.set("general.latitude", lat)
        ctx.set("general.longitude", lon)
        ctx.set("general.place_name", name)
        ctx.set("general.timezone", system_timezone())
        current.set_subtitle(name)
        results.set_visible(False)

    def on_search(_row):
        query = search.get_text().strip()
        if not query:
            return
        from thirties_core.location import search_places

        def done(places, error):
            while (child := results.get_first_child()) is not None:
                results.remove(child)
            if error or not places:
                ctx.toast("No places found" if not error else "Couldn't search (are you online?)")
                return
            for p in places:
                row = Adw.ActionRow(title=p.name, subtitle=f"{p.latitude:.3f}, {p.longitude:.3f}", activatable=True)
                row.connect("activated", lambda _r, p=p: use(p.name, p.latitude, p.longitude))
                results.append(row)
            results.set_visible(True)
        ctx.run_async(lambda: search_places(query), done)

    def on_detect(_btn):
        detect.set_sensitive(False)
        try:
            import gi
            gi.require_version("Geoclue", "2.0")
            from gi.repository import Geoclue
        except (ImportError, ValueError):
            ctx.toast("Location services aren't available; search for your city instead.")
            detect.set_sensitive(True)
            return

        def got(_src, result):
            detect.set_sensitive(True)
            try:
                simple = Geoclue.Simple.new_finish(result)
                loc = simple.get_location()
                lat, lon = loc.get_property("latitude"), loc.get_property("longitude")
            except GLib.Error:
                ctx.toast("Couldn't detect your location; search for your city instead.")
                return
            from thirties_core.location import place_name
            ctx.run_async(lambda: place_name(lat, lon), lambda name, _e: use(name or f"{lat:.3f}, {lon:.3f}", lat, lon))
        Geoclue.Simple.new("tech.redfoxlabs.Thirties", Geoclue.AccuracyLevel.CITY, None, got)

    search.connect("apply", on_search)
    detect.connect("clicked", on_detect)
    units = ["", "fahrenheit", "celsius"]
    unit = Adw.ComboRow(title="Temperatures", subtitle="For the weather the assistant plans around",
                        model=Gtk.StringList.new(["Automatic", "Fahrenheit", "Celsius"]))
    unit.set_selected(units.index(cfg.general.temperature_unit) if cfg.general.temperature_unit in units else 0)
    unit.connect("notify::selected", lambda r, _p: ctx.set("general.temperature_unit", units[r.get_selected()]))
    group.add(unit)
    return group


def schedule_group(ctx: SettingsContext) -> Adw.PreferencesGroup:
    group = Adw.PreferencesGroup(title="Your usual week",
                                 description="Work and sleep are placed on these days automatically; you can always change a single day.")
    cfg = ctx.config().general
    days_row = Adw.ActionRow(title="Work days")
    box = Gtk.Box(spacing=4, valign=Gtk.Align.CENTER)
    buttons = {}
    for key, letter in DAY_NAMES:
        b = Gtk.ToggleButton(label=letter, active=key in cfg.work_days, tooltip_text=key.capitalize())
        b.add_css_class("circular")
        b.add_css_class("day-toggle")
        buttons[key] = b
        box.append(b)

    def on_days(*_):
        ctx.set("general.work_days", [k for k, _ in DAY_NAMES if buttons[k].get_active()])
    for b in buttons.values():
        b.connect("toggled", on_days)
    days_row.add_suffix(box)
    group.add(days_row)
    start = _time_row("Work starts", cfg.work_start_thirty)
    end = _time_row("Work ends", cfg.work_end_thirty + 1)
    bed = _time_row("Bedtime", cfg.sleep_start_thirty)
    wake = _time_row("Wake up", cfg.sleep_end_thirty)
    start.connect("notify::selected", lambda r, _p: ctx.set("general.work_start_thirty", r.get_selected()))
    end.connect("notify::selected", lambda r, _p: ctx.set("general.work_end_thirty", (r.get_selected() - 1) % 48))
    bed.connect("notify::selected", lambda r, _p: ctx.set("general.sleep_start_thirty", r.get_selected()))
    wake.connect("notify::selected", lambda r, _p: ctx.set("general.sleep_end_thirty", r.get_selected()))
    for row in (start, end, bed, wake):
        group.add(row)
    return group


WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def week_group(ctx: SettingsContext) -> Adw.PreferencesGroup:
    """Your week: each weekday's work hours, bedtime and wake-up where they differ from the usual week (stored as
    those differences in general.week, thirties_core/week.py; the set_week tool writes the same), and the day the
    week starts on (general.week_start: week plans and the weekly planning offer)."""
    from thirties_core.week import DAYS, describe_day, with_day_hour
    group = Adw.PreferencesGroup(title="Your week",
                                 description="Days that differ from the usual week. Bedtime is that evening's; "
                                             "wake-up is that morning's.")
    cfg = ctx.config().general
    first = Adw.ComboRow(title="Week starts on", subtitle="For week plans and the weekly planning offer",
                         model=Gtk.StringList.new(WEEKDAY_NAMES))
    week_start = str(getattr(cfg, "week_start", "mon") or "mon").lower()[:3]
    first.set_selected(DAYS.index(week_start) if week_start in DAYS else 0)
    first.connect("notify::selected", lambda r, _p: ctx.set("general.week_start", DAYS[r.get_selected()]))
    group.add(first)
    hours = [("work_start_thirty", "Work starts", 0), ("work_end_thirty", "Work ends", 1),
             ("sleep_start_thirty", "Bedtime", 0), ("sleep_end_thirty", "Wake up", 0)]
    group.days = {}  # weekday key -> (expander, {setting: row}), for tests
    for key, name in zip(DAYS, WEEKDAY_NAMES):
        expander = Adw.ExpanderRow(title=name)
        rows = {}
        for setting, title, shown_after in hours:
            row = _time_row(title, 0)
            row.shown_after = shown_after  # Work ends shows the end of the last work thirty
            rows[setting] = row
            expander.add_row(row)
        syncing = [False]

        def sync(*_args, key=key, expander=expander, rows=rows, syncing=syncing):
            """The day's rows show its hours now (the usual ones where it doesn't differ); work hours only on a
            work day."""
            from datetime import date as _date, timedelta as _td
            from thirties_core.week import day_hours
            gen = ctx.config().general
            monday = _date(2026, 1, 5)
            h = day_hours(gen, monday + _td(days=DAYS.index(key)))
            syncing[0] = True
            try:
                for setting, value in (("work_start_thirty", h.work_start), ("work_end_thirty", h.work_end),
                                       ("sleep_start_thirty", h.sleep_start), ("sleep_end_thirty", h.sleep_end)):
                    rows[setting].set_selected((value + rows[setting].shown_after) % 48)
            finally:
                syncing[0] = False
            for setting in ("work_start_thirty", "work_end_thirty"):
                rows[setting].set_sensitive(h.works)
                rows[setting].set_subtitle("" if h.works else "Not a work day (see Work days above)")
            expander.set_subtitle(describe_day(gen, key))

        def changed(row, _p, setting, key=key, sync=sync, syncing=syncing):
            if syncing[0]:
                return
            gen = ctx.config().general
            ctx.set("general.week", with_day_hour(gen, key, setting, (row.get_selected() - row.shown_after) % 48))
            sync()
        for setting, row in rows.items():
            row.connect("notify::selected", changed, setting)
        expander.connect("notify::expanded", sync)
        sync()
        group.days[key] = (expander, rows)
        group.add(expander)
    return group


def timeline_group(ctx: SettingsContext) -> Adw.PreferencesGroup:
    """Free time in blocks (thirties) or hours: shared with the Timeline's own toggle (timeline_layout.py)."""
    from thirties_core.timeline_layout import DEFAULT_UNITS, UNITS, UNITS_SETTING, normalise_units
    group = Adw.PreferencesGroup(title="Timeline")
    names = {"blocks": "Blocks (thirties)", "hours": "Hours"}
    row = Adw.ComboRow(title="Show free time in", subtitle="\"7 blocks free\" or \"3½ h free\"",
                       model=Gtk.StringList.new([names[u] for u in UNITS]))
    row.set_selected(UNITS.index(normalise_units(ctx.get(UNITS_SETTING, DEFAULT_UNITS))))
    row.connect("notify::selected", lambda r, _p: ctx.set(UNITS_SETTING, UNITS[r.get_selected()]))
    group.add(row)
    group.units_row = row
    return group


# --- the assistant ---

NOT_READY = "Gemma runs privately on this computer. Gemini and Claude run in the cloud and are for developer debugging."


ASSISTANT_TITLE = "Assistant"


def _full_label_factory(combo: Adw.ComboRow) -> Gtk.SignalListItemFactory:
    """A pulldown's open list with each choice's whole label (the default cuts long ones short) and a check on the
    chosen one."""
    factory = Gtk.SignalListItemFactory()
    shown = []

    def mark():
        for item, check in shown:
            check.set_opacity(1 if item.get_position() == combo.get_selected() else 0)

    def setup(_factory, item):
        box = Gtk.Box(spacing=12)
        box.append(Gtk.Label(xalign=0, hexpand=True))
        box.append(Gtk.Image(icon_name="object-select-symbolic"))
        item.set_child(box)

    def bind(_factory, item):
        label, check = item.get_child().get_first_child(), item.get_child().get_last_child()
        label.set_label(item.get_item().get_string())
        shown.append((item, check))
        mark()

    def unbind(_factory, item):
        shown[:] = [(i, c) for i, c in shown if i is not item]

    factory.connect("setup", setup)
    factory.connect("bind", bind)
    factory.connect("unbind", unbind)
    combo.connect("notify::selected", lambda *_: mark())
    return factory


def brain_group(ctx: SettingsContext) -> Adw.PreferencesGroup:
    """Which assistant answers: one pulldown of three (assistant_choice.py), the same as the main menu's Assistant
    section, with Gemma's download and the smaller model shown while Gemma is chosen."""
    from thirties_core import assistant_choice
    from thirties_core.brains import brain_unavailable_reason
    from thirties_core.brains.slm.runtime import find_model
    group = Adw.PreferencesGroup(description=NOT_READY)
    db = getattr(getattr(ctx.core, "scheduler", None), "state_db", None)
    keys = [key for key, _label in assistant_choice.CHOICES]
    combo = Adw.ComboRow(title=ASSISTANT_TITLE)
    combo.set_use_subtitle(True)  # the choice in full, under the title (set before the model, so the first shows)
    combo.set_list_factory(_full_label_factory(combo))  # and in full in the open list
    combo.set_model(Gtk.StringList.new([label for _key, label in assistant_choice.CHOICES]))
    combo.set_selected(keys.index(assistant_choice.current(ctx.config(), db)))
    combo.set_sensitive(not assistant_choice.held())  # held on by the environment for this run
    group.add(combo)
    note = Gtk.Label(wrap=True, xalign=0, margin_top=12, visible=False)  # a plain line under the rows
    note.add_css_class("dim-label")
    group.add(note)

    gemma = Adw.ActionRow(title="Gemma")
    progress = Gtk.ProgressBar(valign=Gtk.Align.CENTER, visible=False, show_text=True)
    progress.set_size_request(160, -1)
    download = Gtk.Button(label="Download", valign=Gtk.Align.CENTER)
    download.add_css_class("suggested-action")
    gemma.add_suffix(progress)
    gemma.add_suffix(download)
    group.add(gemma)

    def chosen():
        return keys[combo.get_selected()] if combo.get_selected() < len(keys) else assistant_choice.FRONTIER

    def refresh():
        choice = chosen()
        have = find_model(ctx.config().assistant.slm_model_path) is not None
        gemma.set_subtitle("Ready" if have else "Needs a one-time download (about 3 GB)")
        gemma.set_visible(choice == assistant_choice.SLM or progress.get_visible())
        download.set_visible(not have and not progress.get_visible())
        why = brain_unavailable_reason("frontier", ctx.config()) if choice != assistant_choice.SLM else None
        said = [why[0].upper() + why[1:]] if why else []
        if choice == assistant_choice.AGENT:
            said.append(assistant_choice.HELD if assistant_choice.held() else agent_mode_hint())
        note.set_label(" ".join(said))
        note.set_visible(bool(said))

    def pick(*_):
        if assistant_choice.held():
            return
        assistant_choice.choose(chosen(), ctx.set)
        refresh_all()

    combo.connect("notify::selected", pick)
    cancel = threading.Event()

    def on_download(_btn):
        from thirties_core.brains.slm.model_download import download_model
        download.set_visible(False)
        progress.set_visible(True)

        def report(done, total):
            GLib.idle_add(lambda: progress.set_fraction(done / total) or
                          progress.set_text(f"{done / 1e9:.1f} of {total / 1e9:.1f} GB") or False)

        def finished(_path, error):
            progress.set_visible(False)
            if error:
                ctx.toast(f"The download stopped: {error}. Press Download to resume.")
            else:
                ctx.toast("Gemma is ready")
                if chosen() == assistant_choice.SLM:
                    ctx.set("assistant.brain", "slm")
            refresh()
        ctx.run_async(lambda: download_model(progress=report, cancel=cancel), finished)

    download.connect("clicked", on_download)
    group.connect("destroy", lambda *_: cancel.set())

    # The smaller model (fit.py): offered on a device under 8 GB, or once the bigger one has failed to fit
    from thirties_core.brains.slm import fit
    small = Adw.ActionRow(title=SMALL_MODEL_TITLE, subtitle=SMALL_MODEL_HINT)
    small_btn = Gtk.Button(valign=Gtk.Align.CENTER)
    small.add_suffix(small_btn)
    group.add(small)

    def refresh_small():
        using = (ctx.get("assistant.slm_model") or "") == fit.SMALL_MODEL
        offered = fit.FitRecord(ctx.core.scheduler.state_db).should_offer() if hasattr(ctx.core, "scheduler") else False
        small.set_visible(chosen() == assistant_choice.SLM and (using or fit.small_device() or offered))
        small_btn.set_label(SMALL_MODEL_BACK if using else SMALL_MODEL_USE)

    def on_small(_btn):
        from thirties_core.brains.slm import model_download as md
        to_small = (ctx.get("assistant.slm_model") or "") != fit.SMALL_MODEL
        gpu = (md.models_dir() / md.GEMMA_E4B.filename).exists() or (md.models_dir() / md.GEMMA_E2B.filename).exists()
        small_btn.set_sensitive(False)

        def finished(said, error):
            small_btn.set_sensitive(True)
            ctx.toast(str(error) if error else said)
            refresh_small()
        ctx.run_async(lambda: fit.swap(to_small, ctx.set, gpu=gpu, cancel=cancel), finished)

    small_btn.connect("clicked", on_small)

    def refresh_all():
        refresh()
        refresh_small()
    group.refresh = refresh_all
    group.combo, group.note, group.gemma_row, group.small_row = combo, note, gemma, small  # for tests
    refresh_all()
    return group


SMALL_MODEL_TITLE = "Smaller model (Gemma 4 E2B)"
SMALL_MODEL_HINT = "2.6 GB and faster, but noticeably less accurate. For devices with less memory."
SMALL_MODEL_USE = "Use it"
SMALL_MODEL_BACK = "Switch back"


def gemini_group(ctx: SettingsContext, on_change=None) -> Adw.PreferencesGroup:
    from thirties_core.inference import gemini_sources_status
    group = Adw.PreferencesGroup(title="Gemini",
                                 description="Gemini runs in Google's cloud. It needs the Antigravity CLI (installed as "
                                             "`agy` and signed in) and/or a Gemini API key.")
    cfg = ctx.config()
    status = gemini_sources_status(cfg)
    agy = Adw.SwitchRow(title="Use the subscription (Antigravity CLI)",
                        subtitle="Found" if status["agy"] else "Not found: install the Antigravity CLI as `agy`",
                        active="agy" in cfg.inference.sources)
    key = Adw.PasswordEntryRow(title="Gemini API key")
    key.set_text(ctx.get("inference.gemini_api_key", "") or "")
    api = Adw.SwitchRow(title="Use the API key", active="api" in cfg.inference.sources)
    first = Adw.ComboRow(title="Try first", model=Gtk.StringList.new(["Subscription", "API key"]))
    order = [x for x in cfg.inference.sources if x in ("agy", "api")]
    first.set_selected(1 if order[:1] == ["api"] else 0)

    def save(*_):
        chosen = [x for x, sw in (("agy", agy), ("api", api)) if sw.get_active()]
        if len(chosen) == 2 and first.get_selected() == 1:
            chosen = ["api", "agy"]
        ctx.set("inference.sources", chosen)
        first.set_sensitive(len(chosen) == 2)
        if on_change:
            GLib.timeout_add(800, lambda: on_change() and False)

    def save_key(value):
        if value == (ctx.get("inference.gemini_api_key", "") or ""):
            return
        ctx.set("inference.gemini_api_key", value)
        save()

    for w in (agy, api):
        w.connect("notify::active", save)
    first.connect("notify::selected", save)
    save_as_you_type(key, save_key)
    for row in (agy, key, api, first):
        group.add(row)
    first.set_sensitive(agy.get_active() and api.get_active())
    return group


CLAUDE_FOLDER_REFUSED = "That folder can't be used: give a full path that isn't your own ~/.claude folder."


def claude_group(ctx: SettingsContext, on_change=None) -> Adw.PreferencesGroup:
    """Claude's developer options: the privacy switch (off by default) and the folder its account lives in."""
    from thirties_core.agent_demo.claude import chosen_profile
    group = Adw.PreferencesGroup(title="Claude",
                                 description="Claude runs in the cloud. It needs the Claude command-line program "
                                             "installed on this computer, and a folder of its own for its sign-in.")
    shield = Adw.SwitchRow(
        title="Hide private details from Claude",
        subtitle="Off by default: Claude sees your private lists as they are. When on, it hides private "
                 "details in chat and tool traffic only; Claude can still read your data directly.",
        active=bool(ctx.get("assistant.agent_demo_shield", False)))
    shield.connect("notify::active", lambda row, _p: ctx.set("assistant.agent_demo_shield", row.get_active()))
    group.add(shield)

    saved = str(getattr(ctx.config().assistant, "agent_cli_profile", "") or "")
    folder_subtitle = "Folder holding your Claude login (never ~/.claude)"
    folder = Adw.ActionRow(title="Claude account folder", subtitle=folder_subtitle)
    entry = Gtk.Entry(text=saved, valign=Gtk.Align.CENTER, width_chars=28, placeholder_text="Full folder path")
    folder.add_suffix(entry)
    folder.set_activatable_widget(entry)

    def save_folder(value):
        if value and not chosen_profile(value):  # ~/.claude (however written) or a path that isn't absolute: refused
            folder.set_subtitle(CLAUDE_FOLDER_REFUSED)
            entry.add_css_class("error")
            return
        folder.set_subtitle(folder_subtitle)
        entry.remove_css_class("error")
        if value != str(getattr(ctx.config().assistant, "agent_cli_profile", "") or ""):
            ctx.set("assistant.agent_cli_profile", value)
            if on_change:
                on_change()

    save_as_you_type(entry, save_folder)
    group.add(folder)
    group.shield_row, group.folder_row, group.folder_entry, group.save_folder = shield, folder, entry, save_folder  # tests
    return group


def agent_mode_hint() -> str:
    """What the Claude choice does, under the Assistant pulldown while it's chosen."""
    from thirties_core.agent_demo import UNDO_COMMAND
    return (f"Each message goes to Claude, which changes your lists and plan itself. Send {UNDO_COMMAND} to take "
            "back its last change.")


# --- tasks ---

def joplin_group(ctx: SettingsContext) -> Adw.PreferencesGroup:
    from thirties_core import joplin_writeback as jw
    group = Adw.PreferencesGroup(title="Joplin",
                                 description="Thirties reads your to-do lists from Joplin. To let it also check things "
                                             "off: in Joplin, open Tools → Options → Web Clipper and enable the Web "
                                             "Clipper Service, then press Connect and click Grant in Joplin.")
    cfg = ctx.config()
    found = cfg.resolve_joplin_db_path() is not None
    conn = Adw.ActionRow(title="Connection")
    connect = Gtk.Button(label="Connect", valign=Gtk.Align.CENTER)
    conn.add_suffix(connect)
    group.add(conn)

    def show_status():
        token = ctx.get("joplin.api_token")
        if token:
            conn.set_subtitle("Connected")
            connect.set_label("Reconnect")
        else:
            conn.set_subtitle("Reading your lists" if found else "Joplin wasn't found on this computer")
            connect.set_label("Connect")
    show_status()

    def on_connect(_btn):
        connect.set_sensitive(False)
        conn.set_subtitle("Waiting for you to click Grant in Joplin…")

        def ask():
            if not jw.clipper_running():
                raise RuntimeError("Joplin's Web Clipper Service isn't running. Enable it in Joplin first.")
            auth = jw.request_access()
            for _ in range(90):
                status, token = jw.check_access(auth)
                if status == "accepted":
                    return token
                if status == "rejected":
                    raise RuntimeError("Access was declined in Joplin.")
                threading.Event().wait(2)
            raise RuntimeError("Joplin didn't answer in time.")

        def done(token, error):
            connect.set_sensitive(True)
            if error:
                ctx.toast(str(error))
            else:
                ctx.set("joplin.api_token", token)
                ctx.toast("Connected to Joplin")
            show_status()
        ctx.run_async(ask, done)

    connect.connect("clicked", on_connect)
    write = Adw.SwitchRow(title="Let Thirties update Joplin",
                          subtitle="Check off finished tasks, add tasks, and add steps when you break one down. "
                                   "It always asks before adding or breaking down.",
                          active=bool(cfg.joplin.write_back))
    write.connect("notify::active", lambda r, _p: ctx.set("joplin.write_back", r.get_active()))
    group.add(write)
    tray = jw.tray_available()
    launch = Adw.SwitchRow(title="Start Joplin when needed",
                           subtitle="If Joplin is closed when Thirties has a change for it. Turn on Joplin's "
                                    "“Start application minimised in the tray icon” option to keep it out of the way."
                           if tray else "If Joplin is closed when Thirties has a change for it. Your desktop shows no "
                                        "tray icons, so Joplin will open as a normal window.",
                           active=bool(cfg.joplin.launch_when_needed))
    launch.connect("notify::active", lambda r, _p: ctx.set("joplin.launch_when_needed", r.get_active()))
    group.add(launch)
    routines = Adw.SwitchRow(title="Untick routines each morning",
                             subtitle="Your routine notes start each day with every item open again.",
                             active=bool(getattr(cfg.joplin, "reset_routines", True)))
    routines.connect("notify::active", lambda r, _p: ctx.set("joplin.reset_routines", r.get_active()))
    group.add(routines)
    filing = Adw.SwitchRow(title="File done items",
                           subtitle="What you finish moves out of its list into a Done note for the month, in a "
                                    "Thirties notebook, as a dated line naming the list. Untick it there to put it back.",
                           active=bool(getattr(cfg.joplin, "file_done", True)))
    filing.connect("notify::active", lambda r, _p: ctx.set("joplin.file_done", r.get_active()))
    group.add(filing)
    return group


def joplin_peer_group(ctx: SettingsContext) -> Adw.PreferencesGroup:
    """The headless Joplin sync peer (thirties_core/joplin_peer.py): the switch, its status, and whatever it
    couldn't read from the Joplin app (the sync target's details, a password, a sign-in, the master password).
    Everything slow (finding Node, installing, syncing, signing in) runs off the UI thread."""
    from thirties_core import joplin_peer as jp
    group = Adw.PreferencesGroup(
        title="Without the Joplin app",
        description="Thirties can run its own copy of Joplin in the background (Joplin's terminal app), synced "
                    "with the same sync target as your Joplin apps. Then your notes, and your other devices, get "
                    "Thirties' changes even when the Joplin app is closed or isn't installed.")
    cfg = ctx.config()
    peer = jp.peer_for(ctx.core.config)
    switch = Adw.SwitchRow(title="Keep Joplin in sync without the Joplin app", active=bool(cfg.joplin.peer_enabled))
    status = Adw.ActionRow(title="Status", subtitle="…")
    setup = Gtk.Button(label="Set up", valign=Gtk.Align.CENTER)
    sync_now = Gtk.Button(label="Sync now", valign=Gtk.Align.CENTER)
    status.add_suffix(setup)
    status.add_suffix(sync_now)
    labels = ["As in the Joplin app"] + [t.label for t in jp.SYNC_TARGETS.values()]
    ids = [0] + list(jp.SYNC_TARGETS)
    target = Adw.ComboRow(title="Sync target", model=Gtk.StringList.new(labels))
    target.set_selected(ids.index(cfg.joplin.peer_target) if cfg.joplin.peer_target in ids else 0)
    details = Adw.ExpanderRow(title="Sync target details", subtitle="What Thirties couldn't read from Joplin")
    password = Adw.PasswordEntryRow(title="Sync password")
    password.set_text(ctx.get("joplin.peer_password", "") or "")
    master = Adw.PasswordEntryRow(title="Encryption master password (if your notes are encrypted)")
    master.set_text(ctx.get("joplin.peer_master_password", "") or "")
    sign_in = Adw.ActionRow(title="Sign in", subtitle="Thirties' copy of Joplin signs in on its own, once")
    sign_btn = Gtk.Button(label="Sign in", valign=Gtk.Align.CENTER)
    sign_in.add_suffix(sign_btn)
    code = Adw.EntryRow(title="Code from the sign-in page", show_apply_button=True)
    for row in (switch, status, target, details, sign_in, code):
        group.add(row)
    field_rows = []
    state = {"busy": False, "sign_in": None}

    def build_fields():
        for row in field_rows:
            details.remove(row)
        field_rows.clear()
        tid, values, desk = peer.target()
        info = jp.SYNC_TARGETS.get(tid)
        target.set_subtitle(f"{desk.label}, as in your Joplin app" if desk.target and tid == desk.target
                            else (info.label if info else "Choose where your Joplin apps sync"))
        for suffix, label, _required in (info.fields if info else ()):
            row = Adw.EntryRow(title=label)
            row.set_text(str(values.get(suffix, "") or ""))

            def save(text, suffix=suffix):
                typed = dict(ctx.get("joplin.peer_target_values", {}) or {})
                if typed.get(suffix, "") != text:
                    typed[suffix] = text
                    ctx.set("joplin.peer_target_values", typed)
            save_as_you_type(row, save)
            field_rows.append(row)
        if info and info.secret:
            field_rows.append(password)
        field_rows.append(master)
        for row in field_rows:
            details.add_row(row)
        sign_in.set_visible(bool(info and info.sign_in))
        sign_in.set_title(f"Sign in to {info.label}" if info else "Sign in")

    def show(snapshot, _error=None):
        if snapshot is None:
            return False
        state_, installed, needs, desktop, st = snapshot
        status.set_subtitle(
            {"no_node": "Needs Node.js (Set up offers to download it)", "not_installed": "Not installed yet"}.get(
                state_) or jp.describe(st, peer.clock(), installed, desktop, needs))
        state["newer"] = "newer_node" in needs
        setup.set_visible(state_ != "ready" or state["newer"])
        setup.set_label("Download Node.js" if state_ == "ready" and state["newer"] else "Set up")
        sync_now.set_visible(state_ == "ready" and switch.get_active())
        details.set_subtitle("Needs: " + ", ".join(jp.NEED_LABELS.get(n, n) for n in needs) if needs
                             else "Read from your Joplin app")
        code.set_visible(bool(state["sign_in"]) and state["sign_in"].kind == "code")
        return False

    def refresh():
        def look():
            return (peer.install_state(), peer.installed_version(), peer.needs(), peer.desktop_up(), peer.status)
        ctx.run_async(look, show)

    def on_switch(row, _p):
        jp.enable(ctx, row.get_active())  # a Data API token is made the first time
        if row.get_active() and setup.get_visible():
            on_setup(setup)  # switched on and not installed: set it up straight away
        else:
            refresh()

    def on_target(row, _p):
        ctx.set("joplin.peer_target", ids[row.get_selected()])
        GLib.timeout_add(800, lambda: build_fields() or refresh() or False)

    def on_setup(_btn):
        if state["busy"]:
            return
        state["busy"] = True
        setup.set_sensitive(False)
        status.set_subtitle("Looking for Node.js…")

        def install(download):
            def work():
                if download:
                    ok, msg = peer.download_node()
                    if not ok:
                        return msg
                return peer.install()[1]

            def done(msg, error):
                state["busy"] = False
                setup.set_sensitive(True)
                ctx.toast(str(error or msg))
                refresh()
            status.set_subtitle("Installing Joplin's terminal app (a few minutes)…")
            ctx.run_async(work, done)

        def found(result, error):
            node, why = result if result else (None, str(error))
            if node is not None and not state.get("newer"):
                install(False)
                return
            if node is not None:
                why = f"Your notes are encrypted, and {node.label} can't decrypt them."
            dialog = Adw.AlertDialog(heading="Node.js is needed",
                                     body=f"{why} Joplin's terminal app runs on Node.js. Thirties can download its "
                                          "own copy (about 30 MB, from nodejs.org) into ~/.local/share/thirties, "
                                          "used only for this.")
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("download", "Download Node.js")
            dialog.set_response_appearance("download", Adw.ResponseAppearance.SUGGESTED)

            def answered(_d, response):
                if response == "download":
                    install(True)
                else:
                    state["busy"] = False
                    setup.set_sensitive(True)
                    refresh()
            dialog.connect("response", answered)
            dialog.present(ctx.parent)
        ctx.run_async(peer.node, found)

    def on_sync(_btn):
        sync_now.set_sensitive(False)
        status.set_subtitle("Syncing…")

        def done(outcome, error):
            sync_now.set_sensitive(True)
            ctx.toast(str(error) if error else ("Synced" if outcome.ok else outcome.message))
            refresh()
        ctx.flush()
        ctx.run_async(peer.sync_now, done)

    def on_sign_in(_btn):
        ctx.flush()
        sign_btn.set_sensitive(False)

        def started(result, error):
            run, msg = result if result else (None, str(error))
            if run is None:
                sign_btn.set_sensitive(True)
                ctx.toast(msg)
                return
            state["sign_in"] = run

            def poll():
                if run.url and not getattr(run, "_opened", False):
                    run._opened = True
                    Gtk.UriLauncher.new(run.url).launch(ctx.parent, None, None, None)
                    if run.kind == "code":
                        code.set_visible(True)
                        sign_in.set_subtitle("Paste the code the page shows below")
                    elif run.kind == "confirm":
                        sign_in.set_subtitle("Sign in in the browser, then press Done")
                        sign_btn.set_label("Done")
                        sign_btn.set_sensitive(True)
                    else:
                        sign_in.set_subtitle("Finish signing in in the browser")
                if run.done.is_set():
                    state["sign_in"] = None
                    sign_btn.set_label("Sign in")
                    sign_btn.set_sensitive(True)
                    code.set_visible(False)
                    outcome = run.outcome
                    sign_in.set_subtitle("Signed in" if outcome and outcome.ok else
                                         (outcome.message if outcome else "The sign-in didn't finish"))
                    refresh()
                    return False
                return True
            GLib.timeout_add(500, poll)
        ctx.run_async(peer.begin_sign_in, started)

    def on_sign_btn(btn):
        run = state["sign_in"]
        if run is not None and run.kind == "confirm":
            run.answer("y")
            btn.set_sensitive(False)
        elif run is None:
            on_sign_in(btn)

    switch.connect("notify::active", on_switch)
    target.connect("notify::selected", on_target)
    setup.connect("clicked", on_setup)
    sync_now.connect("clicked", on_sync)
    sign_btn.connect("clicked", on_sign_btn)
    code.connect("apply", lambda row: state["sign_in"] and state["sign_in"].answer(row.get_text().strip()))
    save_as_you_type(password, lambda text: ctx.set("joplin.peer_password", text)
                     if text != (ctx.get("joplin.peer_password", "") or "") else None)
    save_as_you_type(master, lambda text: ctx.set("joplin.peer_master_password", text)
                     if text != (ctx.get("joplin.peer_master_password", "") or "") else None)
    code.set_visible(False)
    build_fields()
    refresh()
    group.switch, group.status, group.target, group.details = switch, status, target, details  # for tests
    return group


def notebooks_group(ctx: SettingsContext) -> Adw.PreferencesGroup:
    group = Adw.PreferencesGroup(title="What to read")
    cfg = ctx.config()
    names = ctx.core.joplin_engine.list_notebooks()
    expander = Adw.ExpanderRow(title="Notebooks", subtitle="All notebooks" if not cfg.joplin.allowed_notebooks else
                               ", ".join(cfg.joplin.allowed_notebooks))
    switches = {}

    def save(*_):
        on = [n for n, sw in switches.items() if sw.get_active()]
        value = [] if len(on) == len(switches) else on
        ctx.set("joplin.allowed_notebooks", value)
        expander.set_subtitle("All notebooks" if not value else ", ".join(value))
    for name in names:
        sw = Adw.SwitchRow(title=name, active=not cfg.joplin.allowed_notebooks or name in cfg.joplin.allowed_notebooks)
        sw.connect("notify::active", save)
        switches[name] = sw
        expander.add_row(sw)
    if names:
        group.add(expander)
    someday = Adw.EntryRow(title="“Someday” headings (shown, never suggested)")
    someday.set_text(", ".join(cfg.joplin.someday_sections))
    save_as_you_type(someday, lambda text: ctx.set("joplin.someday_sections",
                                                   [x.strip() for x in text.split(",") if x.strip()]))
    group.add(someday)
    list_structure_rows(ctx, group, cfg)
    return group


# The list structure: notes to read beyond the notebooks, what a note that's one thing to do is, where done
# items are filed, and the way to each note's use and time scale. The data is list_settings.py.
ONE_OFF_LABELS = {"item": "One thing to do", "someday": "Someday: kept, never pushed", "ignore": "Skip it"}
DONE_MONTHLY = "Monthly Done notes"
DONE_ROLES_OK = ("ignore", "reference", "")  # a list can't hold done items: only a note of its own


def done_note_row(ctx: SettingsContext, list_settings) -> Adw.ComboRow:
    """Where done items are filed: Thirties' own monthly Done notes, or a note the user picks (one that isn't a
    list: a list's items are things to do)."""
    from thirties_core.lists import ListCatalog
    try:
        notes = ctx.core.joplin_engine.fetch_active_notes() or []
    except Exception:
        notes = []
    roles = ListCatalog(ctx.core.scheduler.state_db).roles() if getattr(ctx.core, "scheduler", None) else {}
    choices = [None] + sorted(({"id": n["id"], "title": n["title"]} for n in notes
                               if (roles.get(n["id"]) or {}).get("role", "") in DONE_ROLES_OK),
                              key=lambda n: n["title"].lower())
    current = ctx.get(list_settings.DONE_NOTE_KEY)
    if isinstance(current, dict) and current.get("id") and not any(c and c["id"] == current["id"] for c in choices):
        choices.append({"id": current["id"], "title": current.get("title") or "(a note)"})  # chosen, gone from view
    row = Adw.ComboRow(title="Where done items are filed",
                       model=Gtk.StringList.new([DONE_MONTHLY] + [c["title"] for c in choices[1:]]))
    index = next((i for i, c in enumerate(choices) if c and isinstance(current, dict) and c["id"] == current.get("id")),
                 0)
    row.set_selected(index)
    row.connect("notify::selected", lambda r, _p: ctx.set(list_settings.DONE_NOTE_KEY, choices[r.get_selected()]))
    row.choices = choices  # for tests
    return row


def list_structure_rows(ctx: SettingsContext, group: Adw.PreferencesGroup, cfg) -> None:
    also = Adw.EntryRow(title="Also read these notes (titles, comma-separated)")
    also.set_text(", ".join(cfg.joplin.whitelist_notes))
    save_as_you_type(also, lambda text: ctx.set("joplin.whitelist_notes",
                                                [x.strip() for x in text.split(",") if x.strip()]))
    group.add(also)
    group.one_off_row = group.done_row = None
    try:
        from thirties_core import list_settings
    except ImportError:  # not in this build
        list_settings = None
    if list_settings is not None:
        modes = list(list_settings.ONE_OFF_CHOICES)
        one_off = Adw.ComboRow(title="A note that's a single thing, not a list", subtitle="How Thirties treats it",
                               model=Gtk.StringList.new([ONE_OFF_LABELS.get(m, m) for m in modes]))
        current = ctx.get(list_settings.ONE_OFF_KEY, "item") or "item"
        one_off.set_selected(modes.index(current) if current in modes else 0)
        one_off.connect("notify::selected", lambda r, _p: ctx.set(list_settings.ONE_OFF_KEY, modes[r.get_selected()]))
        group.add(one_off)
        group.one_off_row = one_off
        group.done_row = done_note_row(ctx, list_settings)
        group.add(group.done_row)
    each = Adw.ActionRow(title="Each note's use and time scale", subtitle="What it's for, and when its items belong",
                         activatable=True)
    each.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))

    def open_lists(_row):
        window = ctx.parent
        if window is None:
            return
        dialog = each.get_ancestor(Adw.Dialog)
        if dialog is not None:
            dialog.close()
        window.activate_action("win.lists", None)
    each.connect("activated", open_lists)
    group.add(each)
    group.also_row, group.each_row = also, each  # for tests


def wishlists_group(ctx: SettingsContext) -> Adw.PreferencesGroup:
    group = Adw.PreferencesGroup(title="Reading and watch lists",
                                 description="Optional. Thirties can suggest from your public want-to-read and "
                                             "watchlists. Your profile must be public; no passwords needed.")
    media = ctx.config().media
    group.add(export_folder_row(ctx))
    for key, title, value in (("media.letterboxd_username", "Letterboxd username", media.letterboxd_username),
                              ("media.serializd_username", "Serializd username", media.serializd_username)):
        row = Adw.EntryRow(title=title)
        row.set_text(value or "")
        save_as_you_type(row, lambda text, key=key: ctx.set(key, text) if text != (ctx.get(key, "") or "") else None)
        group.add(row)
    return group


GOODREADS_HOW = ("On Goodreads: My Books → Import/Export → Export Library, then save the file in this folder. "
                 "Thirties reads the newest one.")


def export_folder_row(ctx: SettingsContext) -> Adw.ActionRow:
    """The folder with Goodreads library exports (this computer's own), and how old the reading list is."""
    from thirties_core.media_sources import reading_list_status
    folder = ctx.config().media.goodreads_export_dir
    row = Adw.ActionRow(title="Goodreads export folder")
    if hasattr(row, "set_subtitle_lines"):
        row.set_subtitle_lines(0)  # the folder, then how old the list is: both in full
    choose = Gtk.Button(label="Choose…", valign=Gtk.Align.CENTER)
    row.add_suffix(choose)

    def show() -> None:
        status = reading_list_status(ctx.config())
        row.set_subtitle("\n".join(x for x in ((ctx.config().media.goodreads_export_dir or "None chosen"),
                                                 status or GOODREADS_HOW) if x))
        row.status = status  # read by the tests

    def on_choose(_btn):
        dialog = Gtk.FileDialog(title="Choose the folder with your Goodreads export")

        def chosen(d, result):
            try:
                f = d.select_folder_finish(result)
            except GLib.Error:
                return
            if f is not None and f.get_path():
                ctx.set("media.goodreads_export_dir", f.get_path())
                show()
        dialog.select_folder(row.get_root() if row.get_root() else None, None, chosen)
    choose.connect("clicked", on_choose)
    row.choose, row.update_status = choose, show  # what the tests call after setting a folder
    show()
    return row


# --- sync ---

def sync_group(ctx: SettingsContext) -> Adw.PreferencesGroup:
    group = Adw.PreferencesGroup(title="Sync between computers",
                                 description="Use a folder that your cloud storage already syncs (Google Drive, "
                                             "Dropbox, Nextcloud…), or a note in Joplin if you have nothing else.")
    cfg = ctx.config().sync
    modes = ["off", "folder", "joplin"]
    mode = Adw.ComboRow(title="Sync", model=Gtk.StringList.new(["Off", "Through a folder", "Through a Joplin note"]))
    mode.set_selected(modes.index(cfg.mode) if cfg.mode in modes else 0)
    folder = Adw.ActionRow(title="Folder", subtitle=cfg.folder or "None chosen")
    choose = Gtk.Button(label="Choose…", valign=Gtk.Align.CENTER)
    folder.add_suffix(choose)

    def on_mode(row, _p):
        ctx.set("sync.mode", modes[row.get_selected()])
        folder.set_visible(modes[row.get_selected()] == "folder")

    def on_choose(_btn):
        dialog = Gtk.FileDialog(title="Choose the sync folder")

        def chosen(d, result):
            try:
                f = d.select_folder_finish(result)
            except GLib.Error:
                return
            if f is not None and f.get_path():
                ctx.set("sync.folder", f.get_path())
                folder.set_subtitle(f.get_path())
        dialog.select_folder(ctx.parent, None, chosen)

    mode.connect("notify::selected", on_mode)
    choose.connect("clicked", on_choose)
    group.add(mode)
    group.add(folder)
    folder.set_visible(cfg.mode == "folder")
    return group


# --- phone and messages ---

PHONE_STEPS = ("On your phone: install Telegram and sign in.\n"
               "In Telegram, search for @BotFather, send /newbot, and answer its two questions (any name, then a "
               "username ending in “bot”).\n"
               "BotFather replies with a token like 123456:ABC-DEF…; copy it into the box below.\n"
               "Press Pair, then send the code it shows to your new bot.")


def phone_group(ctx: SettingsContext) -> Adw.PreferencesGroup:
    from thirties_core.telegram_bridge import TelegramClient, pair_by_code
    steps = "\n".join(f"{i}. {line}" for i, line in enumerate(PHONE_STEPS.split("\n"), 1))
    group = Adw.PreferencesGroup(title="Your phone (Telegram)",
                                 description="Optional. Plan from your phone and get check-ins and reminders there.\n\n"
                                             + steps)
    token = Adw.PasswordEntryRow(title="Bot token")
    token.set_text(ctx.get("telegram.bot_token", "") or "")
    pair = Adw.ActionRow(title="Pair your phone")
    pair_btn = Gtk.Button(label="Pair", valign=Gtk.Align.CENTER)
    pair.add_suffix(pair_btn)
    here = Adw.SwitchRow(title="Run the phone connection on this computer",
                         subtitle="Only one computer should do this.",
                         active=bool(ctx.get("telegram.enabled", False)))
    mirror = Adw.SwitchRow(title="Show the desktop chat on your phone",
                           subtitle="What you type here, and the replies, also go to Telegram, so both show one "
                                    "conversation.",
                           active=bool(ctx.get("telegram.mirror_desktop", True)))
    bot = {"name": ""}

    def show():
        chats = ctx.get("telegram.allowed_chat_ids") or []
        pair.set_subtitle(f"Paired{' with @' + bot['name'] if bot['name'] else ''}" if chats else "Not paired yet")
        pair_btn.set_sensitive(bool(token.get_text().strip()))

    def on_token(value):
        if not value or value == (ctx.get("telegram.bot_token", "") or ""):
            return

        def done(me, error):
            if error:
                ctx.toast("Telegram didn't accept that token")
                return
            ctx.set("telegram.bot_token", value)
            bot["name"] = me.get("username", "")
            ctx.toast(f"Token works: @{bot['name']}")
            show()
        ctx.run_async(lambda: TelegramClient(value).get_me(), done)

    def on_pair(_btn):
        value = token.get_text().strip()
        code = f"{random.randint(1000, 9999)}"
        service = ctx.core.service
        bridge_was_on = service is not None and service.bridge is not None
        if bridge_was_on:
            ctx.core.stop_service()  # one poller at a time
        pair_btn.set_sensitive(False)
        pair.set_subtitle(f"Now send {code} to your bot from your phone…")

        def done(chat, error):
            pair_btn.set_sensitive(True)
            if chat:
                ctx.set("telegram.allowed_chat_ids", [chat["id"]])
                ctx.set("telegram.enabled", True)
                here.set_active(True)
                ctx.toast(f"Paired with {chat['name']}")
            else:
                ctx.toast("Pairing timed out" if not error else f"Pairing failed: {error}")
            if bridge_was_on:
                ctx.core.start_service()
            show()
        ctx.run_async(lambda: pair_by_code(TelegramClient(value), code, timeout=300), done)

    save_as_you_type(token, on_token, delay=900)
    pair_btn.connect("clicked", on_pair)
    here.connect("notify::active", lambda r, _p: ctx.set("telegram.enabled", r.get_active()))
    mirror.connect("notify::active", lambda r, _p: ctx.set("telegram.mirror_desktop", r.get_active()))
    token.connect("changed", lambda *_: show())
    for row in (token, pair, here, mirror):
        group.add(row)
    show()
    return group


# --- reminders Thirties can send on its own: rush tickets (tickets.py), keeping in touch (people.py) ---

RUSH_TITLE = "Rush tickets"
RUSH_TEXT = ("A message on days your theatre has a show that isn't sold out. Tell Thirties which theatre in the "
             "chat. Checked once a day, by this computer only")
NUDGES_TITLE = "Nudges to keep in touch"
NUDGES_TEXT = "A message when it's been a while since you were in touch with someone"


def reminders_group(ctx: SettingsContext) -> Adw.PreferencesGroup:
    """Two switches: the daily rush-ticket check (off unless turned on; this computer only) and the keep-in-touch
    nudges (on unless turned off). Each shows only where its part of Thirties is built in."""
    group = Adw.PreferencesGroup(title="Reminders")
    group.rows = {}
    for module, title, text, default in (("tickets", RUSH_TITLE, RUSH_TEXT, False),
                                         ("people", NUDGES_TITLE, NUDGES_TEXT, True)):
        try:
            key = __import__(f"thirties_core.{module}", fromlist=["SETTING"]).SETTING
        except (ImportError, AttributeError):
            continue
        row = Adw.SwitchRow(title=title, subtitle=text, active=bool(ctx.get(key, default)))
        row.connect("notify::active", lambda r, _p, k=key: ctx.set(k, r.get_active()))
        group.add(row)
        group.rows[key] = row
    group.set_visible(bool(group.rows))
    return group


def messages_group(ctx: SettingsContext) -> Adw.PreferencesGroup:
    group = Adw.PreferencesGroup(title="Messages",
                                 description="Sent to your desktop and, if paired, your phone, never while you're "
                                             "asleep or in a calendar event. Desktop notifications can be switched off "
                                             "in GNOME Settings → Apps → Thirties.")
    cfg = ctx.config()
    levels = [("light", "Light: before calendar events", "A heads-up shortly before each calendar event"),
              ("medium", "Medium: a few times a day", "What's planned at the start of each stretch of the day, and "
                                                      "one check-in at its end (plus heads-ups before calendar events)"),
              ("heavy", "High: for every item", "When each thing starts, and a check-in after each one"),
              ("off", "Off: never", "Only the pings you ask for")]
    level = Adw.ComboRow(title="How often Thirties messages you",
                         model=Gtk.StringList.new([name for _, name, _ in levels]))
    current = getattr(cfg.assistant, "message_level", "medium")
    level.set_selected(next((i for i, (k, _, _) in enumerate(levels) if k == current), 1))
    level.set_subtitle(levels[level.get_selected()][2])

    def on_level(row, _p):
        key, _, note = levels[row.get_selected()]
        row.set_subtitle(note)
        ctx.set("assistant.message_level", key)
    level.connect("notify::selected", on_level)
    delay = Adw.SpinRow.new_with_range(0, 120, 5)
    delay.set_title("Check in this many minutes after")
    delay.set_value(cfg.assistant.checkin_after_minutes)
    background = Adw.SwitchRow(title="Keep running in the background",
                               subtitle="So reminders, check-ins and your phone keep working when Thirties is closed. "
                                        "Quit (Ctrl+Q) stops it until you open Thirties again.",
                               active=bool(ctx.get("background.enabled", True)))

    login = Adw.SwitchRow(title="Start at login",
                          subtitle="Quietly, in the background, so nothing waits for you to open Thirties",
                          active=bool(ctx.get("background.autostart", True)))
    login.set_sensitive(background.get_active())

    def on_background(row, _p):
        ctx.set("background.enabled", row.get_active())
        login.set_sensitive(row.get_active())
        if ctx.app is not None:
            ctx.app.request_background_permission()  # off: out of the login items too
            ctx.app.run_in_background()

    def on_login(row, _p):
        ctx.set("background.autostart", row.get_active())
        if ctx.app is not None:
            ctx.app.request_background_permission()

    # The first message of the day (wake.py): nothing else is sent, and nothing is planned, until you reply.
    firsts = [("wake", "At your wake-up time"), ("sunrise", "At sunrise")]
    first = Adw.ComboRow(title="Morning message",
                         subtitle="One “let me know when you're up” message; your day is planned when you reply",
                         model=Gtk.StringList.new([name for _, name in firsts]))
    first_now = getattr(cfg.assistant, "morning_message_at", "wake")
    first.set_selected(next((i for i, (k, _) in enumerate(firsts) if k == first_now), 0))
    first.connect("notify::selected", lambda r, _p: ctx.set("assistant.morning_message_at", firsts[r.get_selected()][0]))
    items = Adw.SwitchRow(title="List the day's items in it", subtitle="What's on your plate, without times",
                          active=bool(getattr(cfg.assistant, "morning_message_items", True)))
    items.connect("notify::active", lambda r, _p: ctx.set("assistant.morning_message_items", r.get_active()))
    afters = [("nothing", "Nothing"), ("rest", "The rest of today"), ("few", "Only the next few things")]
    after = Adw.ComboRow(title="After a change, show", subtitle="At the end of the reply, on every device",
                         model=Gtk.StringList.new([name for _, name in afters]))
    from thirties_core.whats_next import mode_of
    after_now = mode_of(getattr(cfg.assistant, "after_change", "rest"))
    after.set_selected(next((i for i, (k, _) in enumerate(afters) if k == after_now), 1))
    def choose(key, part, value):
        ctx.set(key, value)
        try:  # the choice here replaces one made in chat for today only
            from thirties_core.reply_extras import clear_today
            clear_today(ctx.core.scheduler.state_db, part)
        except Exception:
            pass
    after.connect("notify::selected",
                  lambda r, _p: choose("assistant.after_change", "whats_next", afters[r.get_selected()][0]))
    unmarked = Adw.SwitchRow(title="Unmarked items under check-ins",
                             subtitle="Under check-ins and start notices",
                             active=bool(getattr(cfg.assistant, "after_change_unmarked", True)))
    unmarked.connect("notify::active",
                     lambda r, _p: choose("assistant.after_change_unmarked", "not_marked", r.get_active()))
    status = Adw.SwitchRow(title="Say which block I'm in",
                           subtitle="“You're in the 10:00 block”, once each time the block changes",
                           active=bool(getattr(cfg.assistant, "status_line", True)))
    status.connect("notify::active", lambda r, _p: choose("assistant.status_line", "status_line", r.get_active()))
    sunrise = Adw.SwitchRow(title="Tell me at sunrise", subtitle="Every day, at the real time: handy for the lights",
                            active=bool(ctx.get("assistant.sunrise_notice", False)))
    sunset = Adw.SwitchRow(title="Tell me at sunset", subtitle="Every day, at the real time",
                           active=bool(ctx.get("assistant.sunset_notice", False)))
    delay.connect("notify::value", lambda r, _p: ctx.set("assistant.checkin_after_minutes", int(r.get_value())))
    background.connect("notify::active", on_background)
    login.connect("notify::active", on_login)
    sunrise.connect("notify::active", lambda r, _p: ctx.set("assistant.sunrise_notice", r.get_active()))
    sunset.connect("notify::active", lambda r, _p: ctx.set("assistant.sunset_notice", r.get_active()))
    for row in (level, first, items, after, unmarked, status, delay, sunrise, sunset, background, login):
        group.add(row)
    return group


SCHEDULE_FORMAT_KEY = "schedule.format"
SCHEDULE_FORMAT_SECTIONS = (
    ("now", "Now"),
    ("next", "Next"),
    ("not_marked", "Not Marked Yet"),
    ("if_time", "If there's time"),
    ("done", "Done today"),
)
SCHEDULE_FORMAT_DEFAULT = {
    "sections": ["now", "next", "not_marked", "if_time"],
    "clock_12h": True,
    "half_hour_blocks": True,
    "hide_envelopes_in_now": True,
    "ranges_only_before_gap": True,
    "group_routines": True,
}
_SCHEDULE_FORMAT_OPTIONS = (
    ("clock_12h", "12-hour clock", "Show 12-hour times instead of 24-hour times"),
    ("half_hour_blocks", "Half-hour blocks", "Round flexible items to half-hour blocks"),
    ("hide_envelopes_in_now", "Hide Work and Sleep in Now", "Show only active tasks and events in the Now section"),
    ("ranges_only_before_gap", "End times only before a gap",
     "Leave out end times when the next item starts right away"),
    ("group_routines", "Group routine steps", "Combine steps of a routine under one heading"),
)


def _normalise_schedule_format(raw) -> dict:
    valid = [tok for tok, _ in SCHEDULE_FORMAT_SECTIONS]
    cfg = dict(SCHEDULE_FORMAT_DEFAULT)
    cfg["sections"] = list(SCHEDULE_FORMAT_DEFAULT["sections"])
    if not isinstance(raw, dict):
        return cfg
    if isinstance(raw.get("sections"), list):
        seen = set()
        cleaned = []
        for tok in raw["sections"]:
            if tok in valid and tok not in seen:
                seen.add(tok)
                cleaned.append(tok)
        cfg["sections"] = cleaned
    for key, _, _ in _SCHEDULE_FORMAT_OPTIONS:
        if key in raw:
            cfg[key] = bool(raw[key])
    return cfg


def schedule_format_group(ctx: SettingsContext) -> Adw.PreferencesGroup:
    """Configurable schedule message layout stored under the shared 'schedule.format' setting."""
    group = Adw.PreferencesGroup(
        title="Schedule format",
        description="Choose which sections appear in schedule messages, their order, and how times are written.",
    )
    state = _normalise_schedule_format(ctx.get(SCHEDULE_FORMAT_KEY))
    all_tokens = [tok for tok, _ in SCHEDULE_FORMAT_SECTIONS]
    labels = dict(SCHEDULE_FORMAT_SECTIONS)
    order = list(state["sections"]) + [tok for tok in all_tokens if tok not in state["sections"]]
    enabled = {tok: (tok in state["sections"]) for tok in all_tokens}
    options = {key: bool(state[key]) for key, _, _ in _SCHEDULE_FORMAT_OPTIONS}

    def save() -> None:
        ctx.set(SCHEDULE_FORMAT_KEY, {
            "sections": [tok for tok in order if enabled[tok]],
            **{key: bool(options[key]) for key, _, _ in _SCHEDULE_FORMAT_OPTIONS},
        })

    sections_box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
    sections_box.add_css_class("boxed-list")
    sections_box.set_margin_bottom(12)
    group.add(sections_box)
    group.sections_box = sections_box
    group.section_rows = {}

    def sync_order() -> None:
        while (child := sections_box.get_first_child()) is not None:
            sections_box.remove(child)
        last = len(order) - 1
        for idx, tok in enumerate(order):
            entry = group.section_rows[tok]
            entry["up"].set_sensitive(idx > 0)
            entry["down"].set_sensitive(idx < last)
            sections_box.append(entry["row"])

    def move(tok: str, delta: int) -> None:
        idx = order.index(tok)
        target = idx + delta
        if not (0 <= target < len(order)):
            return
        order[idx], order[target] = order[target], order[idx]
        sync_order()
        save()

    for tok in all_tokens:
        row = Adw.ActionRow(title=labels[tok])
        up_btn = Gtk.Button(icon_name="go-up-symbolic", valign=Gtk.Align.CENTER,
                            tooltip_text=f"Move {labels[tok]} up")
        up_btn.add_css_class("flat")
        down_btn = Gtk.Button(icon_name="go-down-symbolic", valign=Gtk.Align.CENTER,
                              tooltip_text=f"Move {labels[tok]} down")
        down_btn.add_css_class("flat")
        sw = Gtk.Switch(active=enabled[tok], valign=Gtk.Align.CENTER)
        sw.update_property([Gtk.AccessibleProperty.LABEL], [f"Show {labels[tok]}"])

        up_btn.connect("clicked", lambda _b, t=tok: move(t, -1))
        down_btn.connect("clicked", lambda _b, t=tok: move(t, 1))

        def on_toggle(switch, _p, t=tok):
            enabled[t] = switch.get_active()
            save()

        sw.connect("notify::active", on_toggle)
        row.add_suffix(up_btn)
        row.add_suffix(down_btn)
        row.add_suffix(sw)
        group.section_rows[tok] = {"row": row, "switch": sw, "up": up_btn, "down": down_btn}

    sync_order()

    group.option_rows = {}
    for key, title, subtitle in _SCHEDULE_FORMAT_OPTIONS:
        opt_row = Adw.SwitchRow(title=title, subtitle=subtitle, active=options[key])

        def on_opt(r, _p, k=key):
            options[k] = r.get_active()
            save()

        opt_row.connect("notify::active", on_opt)
        group.add(opt_row)
        group.option_rows[key] = opt_row

    return group


# --- calendars ---

CALENDAR_CHOICES = [("mine", "Mine", "Your commitments: planned around"),
                    ("", "Leave out unless invited", "Shown as someone else's; Thirties asks only when you're invited"),
                    ("ask", "Ask about its events", "Thirties asks once per event (once per series if it repeats)"),
                    ("show", "Show only", "On the Agenda as someone else's; takes no time, never asked about"),
                    ("ignore", "Ignore", "Never read"),
                    ("holidays", "Holidays", "Shown only; on a work day, Work comes off (you can put it back)")]


def calendars_group(ctx: SettingsContext) -> Adw.PreferencesGroup:
    """Per calendar: mine, show only or ignore (O1: a partner's shared calendar kept coming up). Keyed by the
    calendar's name, which is the same on every computer (EDS uids aren't)."""
    group = Adw.PreferencesGroup(title="Calendars",
                                 description="What each calendar from GNOME Online Accounts is to you.")
    engine = getattr(getattr(ctx.core, "scheduler", None), "calendar_engine", None)
    placeholder = Adw.ActionRow(title="Looking for calendars…")
    group.add(placeholder)

    def save(name, key):
        modes = dict(ctx.config().calendar.modes or {})
        if key:
            modes[name.strip().lower()] = key
        else:
            modes.pop(name.strip().lower(), None)
        ctx.set("calendar.modes", modes)

    def fill(calendars, error):
        group.remove(placeholder)
        if error or not calendars:
            group.add(Adw.ActionRow(title="No calendars found",
                                    subtitle="Add one in GNOME Settings → Online Accounts."))
            return
        for cal in calendars:
            choices = CALENDAR_CHOICES if not cal["mine"] else [c for c in CALENDAR_CHOICES if c[0] not in ("", "ask")]
            row = Adw.ComboRow(title=cal["name"], model=Gtk.StringList.new([label for _, label, _ in choices]))
            current = cal["mode"] or ("mine" if cal["mine"] else "")
            index = next((i for i, (k, _, _) in enumerate(choices) if k == current), 0)
            row.set_selected(index)
            row.set_subtitle(choices[index][2])

            def on_pick(r, _p, name=cal["name"], choices=choices):
                key, _, note = choices[r.get_selected()]
                r.set_subtitle(note)
                save(name, key)
            row.connect("notify::selected", on_pick)
            group.add(row)
    lister = getattr(engine, "list_calendars", None)
    ctx.run_async(lister if lister else (lambda: []), fill)
    return group

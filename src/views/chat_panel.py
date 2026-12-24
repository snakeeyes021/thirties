"""Conversational planning interface."""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Callable, List, Optional
import threading
from gi.repository import Gtk, Adw, Pango, GLib, Gdk

from thirties_core.astronomy import get_current_time
from thirties_core.conversation import ConversationManager
from thirties_core.models import DayPlan

logger = logging.getLogger(__name__)


def persist_conversation(manager: ConversationManager) -> None:
    """Store the manager's current conversation after a turn.

    The core saves every turn itself now; this stays for callers, and never writes over a copy another client
    (Telegram, through the background service) saved since: it continues from that copy first.
    """
    save = getattr(manager, "_save", None)
    lock = getattr(manager, "turn_lock", None)
    if not callable(save) or lock is None:
        return
    if not lock.acquire(blocking=False):
        return  # a turn is under way (another message, or Telegram): it saves when it's done; never block the UI
    try:
        catch_up = getattr(manager, "_catch_up", None)
        if callable(catch_up):
            catch_up()
        save()
    except Exception:
        logger.exception("Could not save the conversation")
    finally:
        lock.release()


def spell_checked_view():
    """The message box: a text view with spell check (libspelling, as GNOME Text Editor has it: misspelt
    words underlined, suggestions and the language in the right-click menu), or a plain one where the library
    isn't installed. Returns (view, adapter or None); keep the adapter alive with the view."""
    try:
        import gi
        gi.require_version("GtkSource", "5")
        gi.require_version("Spelling", "1")
        from gi.repository import GtkSource, Spelling
    except (ImportError, ValueError):
        return Gtk.TextView(), None
    try:
        init = getattr(Spelling, "init", None)
        if init is not None:
            init()
        view = GtkSource.View()
        buffer = view.get_buffer()
        buffer.set_highlight_syntax(False)
        buffer.set_style_scheme(None)  # the theme's own look, like the rest of the window
        adapter = Spelling.TextBufferAdapter.new(buffer, Spelling.Checker.get_default())
        view.set_extra_menu(adapter.get_menu_model())
        view.insert_action_group("spelling", adapter)
        adapter.set_enabled(True)
        return view, adapter
    except Exception:  # never in the way of typing
        logger.warning("Spell check couldn't start", exc_info=True)
        return Gtk.TextView(), None


APP_QUIET = 1.5  # seconds of quiet before a turn starts: quick messages typed one after another get one reply (A8)


def message_time(iso: str, tz) -> str:
    """When a message arrived, for under its bubble ("9:41 AM"); "" for messages stored before times were kept."""
    try:
        dt = datetime.fromisoformat(iso)
        return (dt.astimezone(tz) if tz else dt).strftime("%I:%M %p").lstrip("0")
    except (TypeError, ValueError):
        return ""


class ChatMessageWidget(Gtk.Box):
    """Renders a single message bubble in the conversation stream."""

    def __init__(
        self,
        role: str,
        text: str,
        on_action_click: Optional[Callable[[str], None]] = None,
        offer_actions: bool = True,
        time_text: str = "",
        undo_ids: Optional[List[str]] = None,
        on_undo: Optional[Callable[[str, Callable[[dict], None]], None]] = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.role = role
        self.text = text
        self.time_text = time_text  # soak friction 2: times on chat messages
        self.on_action_click = on_action_click if offer_actions else None
        self.undo_ids = list(undo_ids or [])  # the changes this reply made: one tap takes each back
        self.on_undo = on_undo

        self.set_margin_top(6)
        self.set_margin_bottom(6)
        self.set_margin_start(12)
        self.set_margin_end(12)

        self._build_bubble()

    def _build_bubble(self) -> None:
        bubble_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

        if self.role == "user":
            bubble_box.set_halign(Gtk.Align.END)
            user_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            user_col.set_halign(Gtk.Align.END)

            label = Gtk.Label(label=self.text)
            label.set_selectable(True)
            label.set_wrap(True)
            label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            label.set_max_width_chars(44)
            label.set_xalign(1.0)
            label.add_css_class("chat-bubble-user")
            user_col.append(label)

            action_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            action_row.set_halign(Gtk.Align.END)
            action_row.set_margin_top(2)
            self._append_time(action_row)

            copy_btn = Gtk.Button(icon_name="edit-copy-symbolic")
            copy_btn.add_css_class("flat")
            copy_btn.add_css_class("circular")
            copy_btn.set_tooltip_text("Copy message")
            copy_btn.connect("clicked", self._on_copy_clicked)
            action_row.append(copy_btn)

            user_col.append(action_row)
            bubble_box.append(user_col)
        else:
            bubble_box.set_halign(Gtk.Align.START)

            avatar = Gtk.Image.new_from_icon_name("avatar-default-symbolic")
            avatar.set_pixel_size(20)
            avatar.set_valign(Gtk.Align.START)
            avatar.set_margin_top(4)
            bubble_box.append(avatar)

            text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            text_col.set_halign(Gtk.Align.START)

            label = Gtk.Label(label=self.text)
            label.set_selectable(True)
            label.set_wrap(True)
            label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            label.set_max_width_chars(48)
            label.set_xalign(0.0)
            label.add_css_class("chat-bubble-agent")
            text_col.append(label)

            action_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            action_row.set_halign(Gtk.Align.START)
            action_row.set_margin_top(2)
            self._append_time(action_row)

            copy_btn = Gtk.Button(icon_name="edit-copy-symbolic")
            copy_btn.add_css_class("flat")
            copy_btn.add_css_class("circular")
            copy_btn.set_tooltip_text("Copy response")
            copy_btn.connect("clicked", self._on_copy_clicked)
            action_row.append(copy_btn)

            # Suggest quick confirmation pills ONLY for unconfirmed calendar events
            if self.on_action_click:
                lower = self.text.lower()
                if "unconfirmed event" in lower or ("are you attending" in lower and "event" in lower):
                    pills_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)

                    def on_pill(choice: str) -> None:
                        action_row.remove(pills_box)
                        self.on_action_click(choice)

                    yes_btn = Gtk.Button(label="Yes, Attending")
                    yes_btn.add_css_class("suggested-action")
                    yes_btn.add_css_class("pill")
                    yes_btn.connect("clicked", lambda _: on_pill("Yes, attending"))
                    pills_box.append(yes_btn)

                    no_btn = Gtk.Button(label="Decline")
                    no_btn.add_css_class("pill")
                    no_btn.connect("clicked", lambda _: on_pill("Decline"))
                    pills_box.append(no_btn)

                    action_row.append(pills_box)

            text_col.append(action_row)
            if self.undo_ids and self.on_undo:
                text_col.append(self._build_undo_row())
            bubble_box.append(text_col)

        self.append(bubble_box)

    def _build_undo_row(self) -> Gtk.Box:
        """A quiet "Undo" under a reply that changed something: one flat pill per change (one change: just
        "Undo"). Tapping it takes that change back and says what happened in its place."""
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.set_halign(Gtk.Align.START)
        row.set_margin_top(2)
        many = len(self.undo_ids) > 1
        for n, undo_id in enumerate(self.undo_ids, start=1):
            btn = Gtk.Button(label=f"Undo {n}" if many else "Undo")
            btn.add_css_class("flat")
            btn.add_css_class("pill")
            btn.add_css_class("caption")
            btn.set_tooltip_text("Take this change back")
            btn.connect("clicked", self._on_undo_clicked, undo_id, row)
            row.append(btn)
        return row

    def _on_undo_clicked(self, btn: Gtk.Button, undo_id: str, row: Gtk.Box) -> None:
        btn.set_sensitive(False)
        btn.set_label("Undoing…")

        def done(report: dict) -> None:
            if report.get("ok"):
                btn.set_label("Undone")
                btn.set_tooltip_text(str(report.get("summary") or "Taken back."))
                note = str(report.get("summary") or "").strip()
            else:
                err = report.get("error") or {}
                note = str(err.get("message") or "That couldn't be undone.").strip()
                btn.set_label("Undo")
                btn.set_sensitive(True)
            if note:
                label = Gtk.Label(label=note)
                label.set_wrap(True)
                label.set_xalign(0.0)
                label.set_max_width_chars(48)
                label.add_css_class("caption")
                label.add_css_class("dim-label")
                label.set_valign(Gtk.Align.CENTER)
                row.append(label)

        self.on_undo(undo_id, done)

    def _append_time(self, row: Gtk.Box) -> None:
        if not self.time_text:
            return
        label = Gtk.Label(label=self.time_text)
        label.add_css_class("caption")
        label.add_css_class("dim-label")
        label.add_css_class("numeric")
        label.set_valign(Gtk.Align.CENTER)
        row.append(label)

    def _on_copy_clicked(self, btn: Gtk.Button) -> None:
        display = Gdk.Display.get_default()
        if display:
            clipboard = display.get_clipboard()
            clipboard.set(self.text)
        btn.set_icon_name("object-select-symbolic")
        btn.set_tooltip_text("Copied!")
        GLib.timeout_add(1500, self._reset_copy_btn, btn)

    def _reset_copy_btn(self, btn: Gtk.Button) -> bool:
        btn.set_icon_name("edit-copy-symbolic")
        btn.set_tooltip_text("Copy message")
        return False


class ChatPanel(Gtk.Box):
    """Conversation with the planning assistant about the day being shown.

    The transcript always comes from the stored conversation (``history()``), so
    it matches what the Telegram bridge sees: one conversation, wherever it was said. An empty conversation
    shows nothing until the day's first message (the morning's), which is written fresh: better than fixed text.
    """

    def __init__(
        self,
        conversation_manager: ConversationManager | None = None,
        on_plan_updated: Optional[Callable[[DayPlan], None]] = None,
        external_header: bool = False,
    ) -> None:
        """With ``external_header``, the conversation picker and buttons are left for the window to put in
        the chat pane's header bar (``conversations_btn``, ``header_buttons``)."""
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._external_header = external_header
        self.conversation_manager = conversation_manager
        self.on_plan_updated = on_plan_updated
        # Held while a turn runs; the window shares it so its background refresh never reloads the manager
        # under a turn (or a turn starts mid-reload: it waits, off the UI thread).

        self.set_hexpand(True)
        self.set_vexpand(True)
        self.chat_history: list[tuple[str, str]] = []
        self._rendered: list[dict] | None = None
        # Turns in flight, per manager, and the messages sent that aren't in the stored transcript yet: the user can
        # keep typing while a reply is on its way, and what they send meanwhile is answered together (A8).
        self._in_flight: dict[int, int] = {}
        self._pending: list[tuple[ConversationManager, str, str]] = []
        # Conversations the user explicitly switched to, per day; refresh() would
        # otherwise move back to the day's latest one.
        self._pinned: dict[date, str] = {}
        self.on_all_conversations: Optional[Callable[[], None]] = None  # the window opens All conversations

        self._build_header()
        self._build_stream()
        self._build_input_bar()
        if conversation_manager is not None:
            self.set_conversation_manager(conversation_manager, on_plan_updated)

    # --- manager & conversations ---

    @property
    def is_busy(self) -> bool:
        return any(self._in_flight.values())

    @property
    def _busy_manager(self) -> ConversationManager | None:
        """The manager on screen if a turn is in flight for it (else any busy one; None when idle)."""
        if self.conversation_manager is not None and self._in_flight.get(id(self.conversation_manager)):
            return self.conversation_manager
        busy = [m for m, _, _ in self._pending if self._in_flight.get(id(m))]
        return busy[0] if busy else None

    def _tz(self):
        manager = self.conversation_manager
        return manager.day_plan.sunrise.tzinfo if manager is not None else None

    def set_conversation_manager(
        self,
        manager: ConversationManager,
        on_plan_updated: Optional[Callable[[DayPlan], None]] = None,
    ) -> None:
        self.conversation_manager = manager
        if on_plan_updated is not None:
            self.on_plan_updated = on_plan_updated
        self._apply_pin()
        self._update_input_sensitivity()
        self.render(force=True)

    def _day(self) -> date:
        return self.conversation_manager.day_plan.target_date

    def _apply_pin(self) -> None:
        manager = self.conversation_manager
        pinned = self._pinned.get(self._day())
        current = manager.conversation.id if manager.conversation else None
        if pinned and pinned != current and not manager.switch_conversation(pinned):
            self._pinned.pop(self._day(), None)

    def after_store_refresh(self) -> None:
        """Re-render after ``conversation_manager.refresh()`` picked up changes from other clients."""
        if self.conversation_manager is None:
            return
        self._apply_pin()
        self.render()

    def new_conversation(self) -> None:
        if self.conversation_manager is None or self.is_busy:
            return
        self.conversation_manager.new_conversation()
        self._pinned.pop(self._day(), None)
        self.render(force=True)
        self.text_view.grab_focus()

    def switch_conversation(self, conversation_id: str) -> None:
        manager = self.conversation_manager
        if manager is None or self.is_busy or not manager.switch_conversation(conversation_id):
            return
        convs = manager.conversations_for_day()
        if convs and convs[-1].id == conversation_id:
            self._pinned.pop(self._day(), None)
        else:
            self._pinned[self._day()] = conversation_id
        self.render(force=True)
        self.text_view.grab_focus()

    # --- header ---

    def _build_header(self) -> None:
        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        header_box.set_margin_start(12)
        header_box.set_margin_end(12)
        header_box.set_margin_top(8)
        header_box.set_margin_bottom(4)

        # Conversation switcher: the current conversation's title, opening a list of the day's conversations
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.conversation_title = Gtk.Label(label="Planning Assistant")
        self.conversation_title.add_css_class("heading")
        self.conversation_title.set_ellipsize(Pango.EllipsizeMode.END)
        self.conversation_title.set_xalign(0.0)
        self.conversation_title.set_hexpand(True)
        btn_box.append(self.conversation_title)
        btn_box.append(Gtk.Image.new_from_icon_name("pan-down-symbolic"))

        self.conversations_list = Gtk.ListBox()
        self.conversations_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.conversations_list.add_css_class("navigation-sidebar")
        self.conversations_list.connect("row-activated", self._on_conversation_row_activated)

        list_scroller = Gtk.ScrolledWindow()
        list_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        list_scroller.set_propagate_natural_height(True)
        list_scroller.set_max_content_height(360)
        list_scroller.set_min_content_width(280)
        list_scroller.set_child(self.conversations_list)

        self.conversations_popover = Gtk.Popover()
        popover_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        popover_box.append(list_scroller)
        popover_box.append(Gtk.Separator())
        self.all_conversations_btn = Gtk.Button(label="All Conversations…")
        self.all_conversations_btn.add_css_class("flat")
        self.all_conversations_btn.connect("clicked", self._on_all_conversations)
        popover_box.append(self.all_conversations_btn)
        self.conversations_popover.set_child(popover_box)
        self.conversations_popover.connect("show", lambda _p: self._populate_conversations())

        self.conversations_btn = Gtk.MenuButton()
        self.conversations_btn.set_child(btn_box)
        self.conversations_btn.add_css_class("flat")
        self.conversations_btn.set_hexpand(True)
        self.conversations_btn.set_tooltip_text("This day's conversations, or all of them")
        self.conversations_btn.set_popover(self.conversations_popover)
        header_box.append(self.conversations_btn)

        self.new_conv_btn = Gtk.Button(icon_name="chat-message-new-symbolic")
        self.new_conv_btn.add_css_class("flat")
        self.new_conv_btn.set_tooltip_text("New conversation")
        self.new_conv_btn.connect("clicked", lambda _b: self.new_conversation())
        header_box.append(self.new_conv_btn)

        self.copy_all_btn = Gtk.Button(icon_name="edit-copy-symbolic")
        self.copy_all_btn.add_css_class("flat")
        self.copy_all_btn.set_tooltip_text("Copy entire chat transcript")
        self.copy_all_btn.connect("clicked", self._on_copy_all_clicked)
        header_box.append(self.copy_all_btn)

        self.header_buttons = [self.new_conv_btn, self.copy_all_btn]
        if self._external_header:
            for widget in [self.conversations_btn] + self.header_buttons:
                header_box.remove(widget)
            self.conversations_btn.set_hexpand(False)
            self.conversation_title.set_hexpand(False)
            self.conversation_title.set_max_width_chars(28)
            return
        self.append(header_box)
        self.append(Gtk.Separator())

    def _conversation_time(self, iso: str) -> str:
        try:
            dt = datetime.fromisoformat(iso)
            tz = self.conversation_manager.day_plan.sunrise.tzinfo
            return dt.astimezone(tz).strftime("%I:%M %p").lstrip("0")
        except (ValueError, TypeError):
            return ""

    def _populate_conversations(self) -> None:
        while row := self.conversations_list.get_first_child():
            self.conversations_list.remove(row)
        manager = self.conversation_manager
        if manager is None:
            return
        current = manager.conversation.id if manager.conversation else None
        convs = manager.conversations_for_day()
        if not convs:
            empty = Gtk.Label(label="No conversations yet for this day")
            empty.add_css_class("dim-label")
            empty.set_margin_top(12)
            empty.set_margin_bottom(12)
            self.conversations_list.append(empty)
            return
        for conv in reversed(convs):  # newest first
            row = Gtk.ListBoxRow()
            row.conversation_id = conv.id
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            box.set_margin_top(6)
            box.set_margin_bottom(6)
            box.set_margin_start(6)
            box.set_margin_end(6)

            time_lbl = Gtk.Label(label=self._conversation_time(conv.created_at))
            time_lbl.add_css_class("caption")
            time_lbl.add_css_class("dim-label")
            time_lbl.add_css_class("numeric")
            time_lbl.set_size_request(64, -1)
            time_lbl.set_xalign(0.0)
            box.append(time_lbl)

            text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            text_col.set_hexpand(True)
            title_lbl = Gtk.Label(label=conv.title or "New conversation")
            title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            title_lbl.set_width_chars(26)
            title_lbl.set_max_width_chars(40)
            title_lbl.set_xalign(0.0)
            turns = conv.user_turns
            sub_lbl = Gtk.Label(label=f"{turns} message{'s' if turns != 1 else ''}" if turns else "Empty")
            sub_lbl.add_css_class("caption")
            sub_lbl.add_css_class("dim-label")
            sub_lbl.set_xalign(0.0)
            text_col.append(title_lbl)
            text_col.append(sub_lbl)
            box.append(text_col)

            check = Gtk.Image.new_from_icon_name("object-select-symbolic")
            check.set_opacity(1.0 if conv.id == current else 0.0)
            box.append(check)

            row.set_child(box)
            self.conversations_list.append(row)

    def _on_all_conversations(self, _btn) -> None:
        self.conversations_popover.popdown()
        if self.on_all_conversations is not None:
            self.on_all_conversations()

    def open_conversation(self, conversation_id: str) -> None:
        """Show a conversation of the day on screen (picked in All conversations); kept across refreshes."""
        self.switch_conversation(conversation_id)

    def _on_conversation_row_activated(self, _list: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        conv_id = getattr(row, "conversation_id", None)
        self.conversations_popover.popdown()
        if conv_id:
            self.switch_conversation(conv_id)

    def _update_header(self) -> None:
        manager = self.conversation_manager
        conv = manager.conversation if manager else None
        title = conv.title if conv and conv.title else "New conversation"
        self.conversation_title.set_text(title)
        self.new_conv_btn.set_sensitive(not self.is_busy and bool(conv and conv.messages))

    def _on_copy_all_clicked(self, btn: Gtk.Button) -> None:
        lines = []
        for role, text in self.chat_history:
            speaker = "User" if role == "user" else "Assistant"
            lines.append(f"{speaker}:\n{text}\n")
        transcript = "\n".join(lines).strip()
        display = Gdk.Display.get_default()
        if display and transcript:
            clipboard = display.get_clipboard()
            clipboard.set(transcript)
        btn.set_icon_name("object-select-symbolic")
        btn.set_tooltip_text("Transcript copied!")
        GLib.timeout_add(1500, self._reset_copy_all_btn, btn)

    def _reset_copy_all_btn(self, btn: Gtk.Button) -> bool:
        btn.set_icon_name("edit-copy-symbolic")
        btn.set_tooltip_text("Copy entire chat transcript")
        return False

    # --- stream ---

    def _build_stream(self) -> None:
        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.set_vexpand(True)
        self.scrolled.set_hexpand(True)
        self.scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(700)
        clamp.set_tightening_threshold(500)

        self.messages_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.messages_box.set_margin_top(16)
        self.messages_box.set_margin_bottom(16)
        self.messages_box.set_margin_start(8)
        self.messages_box.set_margin_end(8)

        clamp.set_child(self.messages_box)
        self.scrolled.set_child(clamp)
        self.append(self.scrolled)

    def _build_input_bar(self) -> None:
        clamp = Adw.Clamp()
        clamp.set_maximum_size(700)
        clamp.set_tightening_threshold(500)

        input_container = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        input_container.set_margin_start(12)
        input_container.set_margin_end(12)
        input_container.set_margin_top(8)
        input_container.set_margin_bottom(12)

        # Multi-line word-wrapping text view in scrolled container
        overlay = Gtk.Overlay()
        overlay.set_hexpand(True)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_hexpand(True)
        scrolled.set_min_content_height(38)
        scrolled.set_max_content_height(130)
        scrolled.set_propagate_natural_height(True)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.add_css_class("chat-entry-box")

        self.text_view, self.spelling = spell_checked_view()
        self.text_view.add_css_class("chat-input")
        self.text_view.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.text_view.set_hexpand(True)
        self.text_view.set_top_margin(6)
        self.text_view.set_bottom_margin(6)
        self.text_view.set_left_margin(8)
        self.text_view.set_right_margin(8)

        # Key controller for Enter (send) vs Shift+Enter (newline)
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.text_view.add_controller(key_ctrl)

        scrolled.set_child(self.text_view)
        overlay.set_child(scrolled)

        # Dim placeholder label
        self.placeholder = Gtk.Label(label="Ask or plan your day...")
        self.placeholder.add_css_class("dim-label")
        self.placeholder.set_halign(Gtk.Align.START)
        self.placeholder.set_valign(Gtk.Align.START)
        self.placeholder.set_margin_start(10)
        self.placeholder.set_margin_top(8)
        self.placeholder.set_can_target(False)
        overlay.add_overlay(self.placeholder)

        self.text_buffer = self.text_view.get_buffer()
        self.text_buffer.connect("changed", self._on_buffer_changed)

        self.send_btn = Gtk.Button(icon_name="mail-send-symbolic")
        self.send_btn.add_css_class("suggested-action")
        self.send_btn.set_valign(Gtk.Align.END)
        self.send_btn.set_margin_bottom(2)
        self.send_btn.set_tooltip_text("Send (Enter)")
        self.send_btn.connect("clicked", self._on_send_clicked)

        input_container.append(overlay)
        input_container.append(self.send_btn)
        clamp.set_child(input_container)
        self.append(clamp)

    def _on_buffer_changed(self, buf: Gtk.TextBuffer) -> None:
        self.placeholder.set_visible(buf.get_char_count() == 0)

    def _on_key_pressed(self, controller, keyval, keycode, state) -> bool:
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            if not (state & Gdk.ModifierType.SHIFT_MASK):
                self._on_send_clicked(None)
                return True
        return False

    def suggest(self, text: str) -> None:
        """Write a message in the box for the user to send (or change), and put the cursor at its end."""
        self.text_buffer.set_text(text)
        self.text_buffer.place_cursor(self.text_buffer.get_end_iter())
        self.focus_input()

    def focus_input(self) -> None:
        if self.text_view.get_sensitive():
            self.text_view.grab_focus()

    def _update_input_sensitivity(self) -> None:
        # The input stays usable while a reply is on its way: a message sent meanwhile joins the next turn.
        self.text_view.set_sensitive(True)
        self.send_btn.set_sensitive(True)

    def render(self, force: bool = False) -> None:
        """Show the stored transcript of the current conversation (nothing when it's empty)."""
        manager = self.conversation_manager
        if manager is None:
            return
        history = manager.history(times=True)
        self._update_header()
        if not force and history == self._rendered:
            return
        self._rendered = [dict(m) for m in history]
        tz = self._tz()

        self.chat_history.clear()
        while child := self.messages_box.get_first_child():
            self.messages_box.remove(child)

        undo_by_row = self._undo_ids_by_row(manager, history)
        for i, msg in enumerate(history):
            self._append_bubble(msg["role"], msg["content"], offer_actions=(i == len(history) - 1),
                                time_text=message_time(msg.get("at", ""), tz)
                                + (" · not delivered to your phone" if msg.get("undelivered") else ""),
                                undo_ids=undo_by_row.get(i))
        for owner, text, at in self._pending:  # sent, not answered yet
            if owner is manager:
                self._append_bubble("user", text, time_text=message_time(at, tz))
        day = manager.day_plan.target_date  # the day reopened mid-reply has a new manager: still thinking
        if any(self._in_flight.get(id(m)) and m.day_plan.target_date == day for m, _, _ in self._pending):
            self._append_thinking()
        self._scroll_to_bottom()

    def _append_bubble(self, role: str, text: str, offer_actions: bool = False, record: bool = True,
                       time_text: str = "", undo_ids: Optional[List[str]] = None) -> None:
        if record:
            self.chat_history.append((role, text))
        self.messages_box.append(ChatMessageWidget(
            role=role,
            text=text,
            on_action_click=self.send_user_text,
            offer_actions=offer_actions,
            time_text=time_text,
            undo_ids=undo_ids,
            on_undo=self._run_undo if undo_ids else None,
        ))

    # --- one-tap Undo under a reply that changed something ---

    def _undo_ids_by_row(self, manager: ConversationManager, history: list) -> dict:
        """The undo ids each shown reply carries, by its row in ``history``. They live on the stored message
        (``undo_ids``); a history that passes them through is read first. Ids already taken back are left out."""
        raw = [m for m in getattr(getattr(manager, "brain", None), "messages", [])
               if m.get("role") in ("user", "assistant") and str(m.get("content", "")).strip()
               and not m.get("hidden") and not str(m.get("content", "")).startswith("[System check")]
        aligned = len(raw) == len(history)  # the same filter the transcript uses: row i is raw[i]
        found = {}
        for i, msg in enumerate(history):
            if msg.get("role") != "assistant":
                continue
            ids = list(msg.get("undo_ids") or (raw[i].get("undo_ids") if aligned else None) or [])
            if ids:
                found[i] = ids
        if not found:
            return found
        standing = self._standing_undo_ids(manager, [u for ids in found.values() for u in ids])
        return {i: [u for u in ids if u in standing] for i, ids in found.items() if any(u in standing for u in ids)}

    @staticmethod
    def _standing_undo_ids(manager: ConversationManager, ids: List[str]) -> set:
        """Which of these changes are still in place (not taken back since)."""
        scheduler = getattr(manager, "scheduler", None)
        if scheduler is None:
            return set(ids)
        try:
            marks = ",".join("?" for _ in ids)
            with scheduler.state_db._get_connection() as conn:
                gone = {r["undo_id"] for r in conn.execute(
                    f"SELECT undo_id FROM verb_calls WHERE undo_id IN ({marks}) AND undone_by IS NOT NULL", ids)}
            return set(ids) - gone
        except Exception:  # journal table absent: nothing undoable yet
            logger.debug("Couldn't read the undo journal", exc_info=True)
            return set(ids)

    def _run_undo(self, undo_id: str, done: Callable[[dict], None]) -> None:
        """Take one change back (the same call as the typed undo command, as the user's own) and refresh the day."""
        manager = self.conversation_manager
        if manager is None:
            done({"ok": False, "error": {"message": "There's no conversation open."}})
            return

        def worker() -> None:
            try:
                from thirties_core import verbs
                tools = manager.tools
                services = getattr(tools, "services", None)
                assistant = getattr(tools, "assistant", None)
                ctx = verbs.VerbContext(
                    scheduler=manager.scheduler,
                    joplin_engine=getattr(services, "joplin", None),
                    writer_factory=getattr(assistant, "_writer", None),
                    origin="user_command",
                    message="Undo button",
                    plan_tools=tools,
                    assistant_tools=assistant,
                    services=services,
                )
                with manager.turn_lock:  # not in the middle of a reply
                    report = verbs.run("undo", {"id": undo_id}, ctx)
                    if report.get("ok"):
                        manager.refresh()
            except Exception as e:
                logger.exception("Undo failed")
                report = {"ok": False, "error": {"message": str(e) or e.__class__.__name__}}
            GLib.idle_add(self._on_undo_finished, manager, report, done)

        threading.Thread(target=worker, daemon=True).start()

    def _on_undo_finished(self, manager: ConversationManager, report: dict, done: Callable[[dict], None]) -> bool:
        done(report)
        if report.get("ok") and self.on_plan_updated:
            self.on_plan_updated(manager.day_plan)  # the day view shows the change taken back
        return False

    def _append_thinking(self) -> None:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.set_margin_start(12)
        row.set_margin_top(6)
        row.add_css_class("chat-thinking")
        spinner = Adw.Spinner()
        spinner.set_size_request(16, 16)
        row.append(spinner)
        label = Gtk.Label(label="Thinking…")
        label.add_css_class("dim-label")
        row.append(label)
        self.messages_box.append(row)

    def add_message(self, role: str, text: str, time_text: str = "") -> None:
        """Show a message that is not (yet) in the stored transcript."""
        self._append_bubble(role, text, time_text=time_text)
        self._scroll_to_bottom()

    def _scroll_to_bottom(self) -> None:
        def do_scroll():
            adj = self.scrolled.get_vadjustment()
            target = adj.get_upper() - adj.get_page_size()
            if target > 0:
                adj.set_value(target)
            return False
        GLib.idle_add(do_scroll)
        GLib.timeout_add(80, do_scroll)

    # --- sending ---

    def _on_send_clicked(self, _widget) -> None:
        start, end = self.text_buffer.get_bounds()
        text = self.text_buffer.get_text(start, end, True).strip()
        if not text:
            return
        self.text_buffer.set_text("")
        self.send_user_text(text)

    def send_user_text(self, text: str) -> None:
        """Send a message. While a reply is on its way, more can be sent: they wait for that turn and are
        answered together in the next one (ConversationManager's inbox)."""
        manager = self.conversation_manager
        if manager is None:
            return
        entry = (manager, text, get_current_time(self._tz()).isoformat(timespec="seconds"))
        self._pending.append(entry)
        self._in_flight[id(manager)] = self._in_flight.get(id(manager), 0) + 1
        self._update_input_sensitivity()
        self.render(force=True)

        def worker():
            error = None
            try:
                manager.send_user_message(text, quiet=APP_QUIET)
            except Exception as e:  # keep the UI alive if the model or a tool fails
                logger.exception("Assistant turn failed")
                error = str(e) or e.__class__.__name__
            GLib.idle_add(self._on_turn_finished, manager, error, entry)

        threading.Thread(target=worker, daemon=True).start()

    def _on_turn_finished(self, manager: ConversationManager, error: str | None, entry=None) -> bool:
        persist_conversation(manager)
        if entry in self._pending:
            self._pending.remove(entry)
        left = self._in_flight.get(id(manager), 1) - 1
        if left > 0:
            self._in_flight[id(manager)] = left
        else:
            self._in_flight.pop(id(manager), None)
        current = self.conversation_manager
        if current is not manager and current.day_plan.target_date == manager.day_plan.target_date:
            current.refresh()  # the same day was reopened while the turn ran
        self._update_input_sensitivity()
        self.render(force=True)
        if error and current is manager:
            self.add_message("assistant", f"Sorry, something went wrong: {error}")
        self.focus_input()
        if self.on_plan_updated:
            self.on_plan_updated(manager.day_plan)
        return False

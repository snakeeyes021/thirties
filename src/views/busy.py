"""A spinner in place of a button's own content while the action it started is running.

The button keeps its size and can't be pressed again; ``show(button, False)`` puts it back as it was. The views
rebuild their buttons, so they remember which action is running and call ``show`` again after each rebuild.
"""

from __future__ import annotations

from gi.repository import Adw, Gtk


def is_busy(button: Gtk.Widget) -> bool:
    return getattr(button, "_busy_restore", None) is not None


def show(button: Gtk.Widget, busy: bool) -> None:
    """Start or stop the spinner on a Gtk.Button or a labelled Gtk.MenuButton. Safe to call twice."""
    if busy == is_busy(button):
        return
    if not busy:
        restore = button._busy_restore
        button._busy_restore = None
        restore()
        button.set_sensitive(True)
        return
    label, icon = button.get_label(), button.get_icon_name()
    button.set_size_request(button.measure(Gtk.Orientation.HORIZONTAL, -1)[1], -1)  # no arrow while busy
    hidden = Gtk.Label(label=label) if label is not None else Gtk.Image(icon_name=icon)
    hidden.set_opacity(0)  # holds the button's size
    overlay = Gtk.Overlay(child=hidden)
    spinner = Adw.Spinner(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
    spinner.set_size_request(16, 16)
    overlay.add_overlay(spinner)
    button.set_child(overlay)
    style = "text-button" if label is not None else "image-button"
    button.add_css_class(style)  # the padding it had

    def restore() -> None:
        button.set_size_request(-1, -1)
        button.remove_css_class(style)
        button.set_child(None)
        if label is not None:
            button.set_label(label)
        else:
            button.set_icon_name(icon)

    button._busy_restore = restore
    button.set_sensitive(False)

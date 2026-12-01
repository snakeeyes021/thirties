"""Configuration management and path resolution for Thirties."""

from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class GeneralConfig:
    latitude: float = 38.8895
    longitude: float = -77.0353
    timezone: str = "America/New_York"
    place_name: str = ""  # shown in Preferences ("Washington, D.C."); the coordinates are what count
    temperature_unit: str = ""  # "fahrenheit" or "celsius"; empty: from the locale
    work_start_thirty: int = 17   # 08:30 AM
    work_end_thirty: int = 31     # last work thirty starts 3:30 PM, so work ends 4:00 PM
    sleep_start_thirty: int = 46  # 11:00 PM
    sleep_end_thirty: int = 14    # 07:00 AM (exclusive: sleep ends at this time)
    # Days that get default work (mon..sun), as the user said them (Preferences, or set_week). None until they do: a
    # guessed week put Work on days the user was off (work_pattern.py).
    work_days: List[str] = field(default_factory=list)
    # What's different on some weekdays, e.g. {"sat": {"sleep_end_thirty": 18}} (thirties_core/week.py).
    week: Dict[str, Dict[str, int]] = field(default_factory=dict)
    week_start: str = "mon"  # the first day of the user's week: week plans and the week's planning session


@dataclass
class JoplinConfig:
    db_path: Optional[str] = None
    api_token: str = ""
    api_port: int = 41184
    api_host: str = "127.0.0.1"
    write_back: bool = False          # the user allowed Thirties to check off, add and break down tasks
    launch_when_needed: bool = False  # start Joplin (minimized) when a write-back needs it and it isn't running
    reset_routines: bool = True       # with write-back: untick routine notes each morning
    file_done: bool = True            # with write-back: done items move to the month's Done note (done_log.py)
    # The headless sync peer (joplin_peer.py): Thirties' own copy of Joplin, for when the Joplin app is closed or
    # not installed. It syncs with the same sync target as the user's Joplin apps.
    peer_enabled: bool = False
    peer_port: int = 41210            # its Data API; clear of the desktop app's 41184-41194
    peer_token: str = ""              # its Data API token (made by Thirties; a secret)
    peer_target: int = 0              # Joplin's sync.target id; 0: the one the desktop app uses
    peer_target_values: Dict[str, str] = field(default_factory=dict)  # sync.N.* the user typed (path, username…)
    peer_password: str = ""           # the sync target's password (a secret)
    peer_master_password: str = ""    # the end-to-end encryption master password, if the notes are encrypted
    # Notebooks to read tasks from (empty: all of them except the excluded ones), and single notes to add.
    allowed_notebooks: List[str] = field(default_factory=list)
    excluded_notebooks: List[str] = field(default_factory=lambda: ["Archive"])
    whitelist_notes: List[str] = field(default_factory=list)
    # Note headings whose checklist items are "someday/maybe": kept visible, never pushed.
    someday_sections: List[str] = field(
        default_factory=lambda: ["Probation", "Someday", "Maybe", "Someday/Maybe", "Backburner"]
    )


@dataclass
class CalendarConfig:
    primary_calendar_id: str = "primary"
    default_ignore_secondary: bool = False  # true: events on calendars that aren't yours are ignored entirely
    # Calendars to read, by display name or uid (empty: all enabled calendars).
    include_calendars: List[str] = field(default_factory=list)
    exclude_calendars: List[str] = field(default_factory=lambda: ["Birthdays & Anniversaries"])
    # Your addresses, used to read your RSVP on invites; found automatically from GNOME Online Accounts.
    my_emails: List[str] = field(default_factory=list)
    # Per calendar, by display name (lowercased): "mine", "show" (show only) or "ignore" (calendar_engine).
    modes: Dict[str, str] = field(default_factory=dict)


@dataclass
class InferenceConfig:
    backend: str = "gemini"  # "gemini" (agy if installed, else the API), "gemini_api", "antigravity", "litert", "mock"
    gemini_model: str = "gemini-3.8-flash-low"
    gemini_api_key: str = ""
    agy_path: Optional[str] = None
    # Where the Gemini brain gets its model, in order of preference: "agy" (subscription) and/or "api" (key).
    sources: List[str] = field(default_factory=lambda: ["agy", "api"])
    litert_model_path: str = "~/.local/share/thirties/models/gemma-4-e2b.litertlm"
    temperature: float = 0.2
    timeout_seconds: float = 60.0


@dataclass
class AssistantConfig:
    brain: str = "frontier"  # "frontier" (large model, one rich prompt) or "slm" (on-device Gemma pipeline)
    slm_model_path: str = ""  # empty: look in ~/.local/share/thirties/models
    slm_model: str = ""       # which on-device model (brains/slm/catalog.py); empty: Gemma 4 E4B. "gemma-4-e2b" on small devices
    slm_voice: bool = True    # SLM: rewrite template replies naturally (facts are verified, else the template is used)
    # A developer switch: offer Gemini on the shared pipeline (parked, docs/SLM_BRAIN.md) to /brain. Off; the env
    # var THIRTIES_OFFER_PIPELINE=1 turns it on too. Gemma and Gemini are always offered.
    offer_pipeline: bool = False
    offer_gemma: bool = False  # no longer read (Gemma is always offered): kept so a config file that sets it loads
    # The one-prompt turn's bookkeeping (failures per item, every round checked, spent drafts, replies glued onto
    # calls, an ambiguous "done" asking): off until its study passes; off is the turn as it was before.
    turn_bookkeeping: bool = False
    checkins: bool = True     # ask "did you get to X?" after planned items end (Telegram)
    checkin_after_minutes: int = 10
    # How often Thirties messages on its own: "off" (only reminders asked for), "light" (a heads-up before
    # calendar events), "medium" (plus the start and end of each stretch of the day), "heavy" (every item).
    message_level: str = "medium"
    # The first message of the day (wake.py), the only one before the user replies: "at sunrise" or at the
    # scheduled wake-up ("wake": when the night's Sleep is planned to end); with or without the day's items.
    morning_message_at: str = "wake"
    morning_message_items: bool = True
    # After a turn that changed something, the reply ends with: "nothing", "rest" (the block you're in and every
    # row to the end of today: whats_next.py) or "few" (only the next few rows); rendered by Python, never by the
    # model. "next" (kept by earlier versions) reads as "rest" (whats_next.mode_of).
    after_change: str = "rest"
    after_change_unmarked: bool = True  # the Not marked yet list under check-ins and start notices
    status_line: bool = True  # "You're in the 10:00 block: …" in replies (reply_extras.py); again only once it changed
    # When the chosen model's usage limit is reached, a simpler assistant answers until it resets (fallback.py):
    # a second model through the same subscription, capped per 5 hours; then the on-device one if it's offered
    # and installed; else chat waits, and everything else keeps working
    quota_fallback: bool = True
    fallback_model: str = "gemini-4-argon-low"
    fallback_calls_per_5h: int = 20
    sunrise_notice: bool = False  # a message at sunrise every day (sun_notices.py), e.g. to switch the lights
    sunset_notice: bool = False
    # A developer switch: Agent mode (agent_mode/). Each turn goes to one full model run, acting on the lists and
    # the plan through plain tools, instead of to Thirties' own assistant. Off by default; also on with
    # THIRTIES_AGENT_MODE=1 or the Assistant choice in the app. Which model takes the turn: the second brain's
    # name (another model's CLI, agent_mode CliBrain) or "agy" (Gemini through agy, agent_mode/session.py). The
    # model and its effort, apart.
    agent_mode: bool = False
    agent_brain: str = "claude"
    agent_model: str = ""  # empty: the brain's own default (DEFAULT_CLI_MODEL, session.DEFAULT_MODEL)
    agent_effort: str = "low"  # agy's
    agent_cli_effort: str = "medium"  # the second brain's thinking effort
    # the second brain's profile: the folder its CLI signs in from, chosen on purpose; unset, it doesn't run
    agent_cli_profile: str = ""
    agent_timeout_seconds: float = 600.0


@dataclass
class TelegramConfig:
    enabled: bool = False
    bot_token: str = ""
    allowed_chat_ids: List[int] = field(default_factory=list)
    notify_block_transitions: bool = True
    poll_interval_seconds: float = 2.0
    mirror_desktop: bool = True  # the desktop chat is also sent to the phone, marked as from the desktop (T2)


@dataclass
class SyncConfig:
    mode: str = "off"     # "off", "folder" (files in a folder the user picks) or "joplin" (a Joplin note)
    folder: str = ""
    enabled: bool = False  # derived from mode
    notebook_name: str = "Archive"
    sync_subfolder: str = "Thirties_System"
    sync_note_title: str = "Thirties_State_Sync"
    device_id: Optional[str] = None
    auto_push_on_change: bool = True
    auto_pull_on_startup: bool = True


@dataclass
class MediaConfig:
    """Public media wishlists (read-only, no logins). Empty values disable a source."""
    goodreads_user_id: str = ""
    goodreads_shelves: List[str] = field(default_factory=lambda: ["to-read"])
    # A folder on this computer holding Goodreads library exports (CSV); the newest is the reading list
    goodreads_export_dir: str = ""
    letterboxd_username: str = ""
    serializd_username: str = ""
    cache_hours: float = 12.0
    # Per refresh, at most this many extra page loads to fill in missing
    # Letterboxd directors / Serializd premiere years (results are remembered).
    detail_lookups_per_refresh: int = 25


@dataclass
class ThirtiesConfig:
    general: GeneralConfig = field(default_factory=GeneralConfig)
    joplin: JoplinConfig = field(default_factory=JoplinConfig)
    calendar: CalendarConfig = field(default_factory=CalendarConfig)
    inference: InferenceConfig = field(default_factory=InferenceConfig)
    sync: SyncConfig = field(default_factory=SyncConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    assistant: AssistantConfig = field(default_factory=AssistantConfig)
    media: MediaConfig = field(default_factory=MediaConfig)

    # Where load_config() found the file (None: there was none, the built-in defaults), and why it couldn't be read
    # when it couldn't (then the defaults stand in, and the app does no background work: AppCore.start_service).
    # Plain attributes, not fields: every field is a config section.
    loaded_from = None
    load_error = None

    def resolve_joplin_db_path(self, desktop_only: bool = False) -> Optional[Path]:
        """Locate Joplin's database.sqlite, checking configured path, ~/.config, and Flatpak paths.

        With the sync peer on, this is whichever copy is current (the desktop app's while it runs, else the
        peer's once it has synced since): every reader goes through here. ``desktop_only``: the desktop app's own.
        """
        if not desktop_only and self.joplin.peer_enabled:
            from thirties_core.joplin_peer import reading_db_path
            return reading_db_path(self, self.resolve_joplin_db_path(desktop_only=True))
        candidates: List[Path] = []

        if self.joplin.db_path:
            candidates.append(Path(os.path.expanduser(self.joplin.db_path)))

        home = Path.home()
        candidates.extend([
            home / ".config" / "joplin-desktop" / "database.sqlite",
            home / ".var" / "app" / "net.cozic.joplin_desktop" / "config" / "joplin-desktop" / "database.sqlite",
        ])

        for path in candidates:
            if path.is_file():
                return path

        return None

    def resolve_state_db_path(self) -> Path:
        """Return the path to Thirties local state database."""
        data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
        state_dir = data_home / "thirties"
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return state_dir / "state.sqlite"


def _in_flatpak() -> bool:
    return Path("/.flatpak-info").exists() or bool(os.environ.get("FLATPAK_ID"))


def config_path_candidates() -> List[Path]:
    """Where config.toml may be, best first. Inside the Flatpak, XDG_CONFIG_HOME is the app's own folder
    (~/.var/app/<id>/config), which shows the host's ~/.config/thirties only through the manifest's
    xdg-config/thirties permission; the host's own path is tried after it, so the Flatpak and a host process
    read the same file."""
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    paths = [config_home / "thirties" / "config.toml"]
    if _in_flatpak():
        paths.append(Path.home() / ".config" / "thirties" / "config.toml")
    return list(dict.fromkeys(paths))


def get_default_config_path() -> Path:
    candidates = config_path_candidates()
    return next((p for p in candidates if p.is_file()), candidates[0])


def load_config(config_path: Optional[Path | str] = None) -> ThirtiesConfig:
    """Load configuration from a TOML file; with none, the built-in defaults. A file that exists but can't be read
    is said plainly in the log and recorded (``load_error``), never passed over in silence."""
    path = Path(config_path) if config_path else get_default_config_path()
    path = Path(os.path.expanduser(str(path)))

    if not path.is_file():
        return ThirtiesConfig()

    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except Exception as e:
        logger.error("Couldn't read the config file %s (%s): using the built-in defaults instead.", path, e)
        cfg = ThirtiesConfig()
        cfg.loaded_from, cfg.load_error = path, f"{path}: {e}"
        return cfg

    general_data = data.get("general", {})
    joplin_data = data.get("joplin", {})
    calendar_data = data.get("calendar", {})
    inference_data = data.get("inference", {})
    sync_data = data.get("sync", {})
    telegram_data = data.get("telegram", {})
    assistant_data = data.get("assistant", {})
    media_data = data.get("media", {})

    if sync_data.get("enabled") and "mode" not in sync_data:
        sync_data = {**sync_data, "mode": "joplin"}

    cfg = ThirtiesConfig(
        general=GeneralConfig(**general_data) if general_data else GeneralConfig(),
        joplin=JoplinConfig(**joplin_data) if joplin_data else JoplinConfig(),
        calendar=CalendarConfig(**calendar_data) if calendar_data else CalendarConfig(),
        inference=InferenceConfig(**inference_data) if inference_data else InferenceConfig(),
        sync=SyncConfig(**sync_data) if sync_data else SyncConfig(),
        telegram=TelegramConfig(**telegram_data) if telegram_data else TelegramConfig(),
        assistant=AssistantConfig(**assistant_data) if assistant_data else AssistantConfig(),
        media=MediaConfig(**media_data) if media_data else MediaConfig(),
    )
    cfg.loaded_from = path
    return cfg

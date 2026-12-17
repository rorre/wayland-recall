"""Configuration, filesystem layout and persisted daemon state."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from dataclasses import asdict, dataclass, fields
from pathlib import Path

log = logging.getLogger(__name__)

APP = "wayland-recall"

# Env overrides: RECALL_<NAME> maps onto the config field of the same name.
_ENV = {
    "RECALL_DATA_DIR": "data_dir",
    "RECALL_SOURCE": "capture_source",
    "RECALL_PORT": "server_port",
    "RECALL_RETENTION_DAYS": "retention_days",
    "RECALL_VLM_BASE_URL": "vlm_base_url",
    "RECALL_VLM_MODEL": "vlm_model",
    "RECALL_VLM_API_KEY": "vlm_api_key",
}

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}
_REVIEW_TIME = re.compile(r"^(?:[01]?\d|2[0-3]):[0-5]\d$")

# The config page's sections, in order. Every dataclass field must appear in
# exactly one, unless it is in READONLY; `_check_sections` below enforces that,
# so the page cannot silently miss a setting when a field is added.
SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Storage", ("data_dir",)),
    ("Capture", ("capture_source", "capture_width", "fps", "webp_quality", "webp_method",
                 "hash_size", "hash_threshold", "heartbeat_seconds", "watchdog_seconds",
                 "restart_delay_seconds", "cursor_mode")),
    ("Power and session", ("pause_on_sleep", "pause_on_lock", "pause_on_screensaver",
                           "pause_on_idle", "idle_stop_delay_seconds", "wake_settle_seconds")),
    ("Retention", ("retention_days", "cleanup_interval_hours")),
    ("Notifications", ("notify_on_start", "daily_review")),
    ("Web server", ("server_port", "server_idle_seconds")),
    ("Vision model", ("vlm_base_url", "vlm_model", "vlm_api_key", "vlm_timeout_seconds",
                      "vlm_max_tokens")),
    ("Summarization", ("summary_max_frames", "history_count", "history_max_age_minutes",
                       "samples_per_summary")),
    ("Contact sheets", ("sheet_columns", "sheet_tile_width", "sheet_gap_seconds", "sheet_jpeg_quality")),
)

HINTS = {
    "data_dir": "where frames, summaries and this file live; set with --data-dir or RECALL_DATA_DIR",
    "capture_source": "portal (screen-share prompt) or testsrc (no prompt, for debugging)",
    "capture_width": "videoscale target; the height follows the source aspect ratio",
    "fps": "frames per second kept by videorate",
    "webp_quality": "0-100",
    "webp_method": "libwebp effort 0-6: 0 fastest, 4-6 smallest files",
    "hash_size": "dhash bits per side (16 = 256-bit hash)",
    "hash_threshold": "hamming distance above which a frame counts as new",
    "heartbeat_seconds": "store an unchanged frame at least this often",
    "watchdog_seconds": "no frame for this long restarts the stream",
    "restart_delay_seconds": "wait between capture restart attempts",
    "cursor_mode": "1 = hidden, 2 = embedded (anything else embeds when the portal allows)",
    "idle_stop_delay_seconds": "keep recording this long after logind reports idle",
    "wake_settle_seconds": "wait before renegotiating after a wake or unlock",
    "retention_days": "frames and contact sheets older than this are deleted",
    "cleanup_interval_hours": "how often the retention sweep runs",
    "daily_review": "local HH:MM for the daily notification; empty disables it",
    "server_port": "preferred review-server port, used when it is free",
    "server_idle_seconds": "the server exits after this long without a request",
    "vlm_base_url": "OpenAI-compatible endpoint, e.g. http://127.0.0.1:11434/v1",
    "vlm_model": "vision model served at that endpoint",
    "vlm_api_key": "bearer token for cloud endpoints; empty for a local Ollama",
    "vlm_timeout_seconds": "per-request timeout",
    "vlm_max_tokens": "output budget per request; a reasoning model spends it on its trace before the JSON",
    "summary_max_frames": "max frames sent per summary block, sampled uniformly across its time span",
    "history_count": "previous summaries sent as text context for each block",
    "history_max_age_minutes": "how far back prior summaries may be used as context",
    "samples_per_summary": "sample screenshots kept and previewed per summary",
    "sheet_columns": "tiles per side; columns squared = tiles per sheet",
    "sheet_tile_width": "pixels per tile in the contact sheet",
    "sheet_gap_seconds": "a longer pause between frames starts a new sheet group",
    "sheet_jpeg_quality": "1-100",
}

CHOICES = {"capture_source": ("portal", "testsrc")}

_RANGES = {
    "capture_width": (160, 7680),
    "fps": (1, 120),
    "webp_quality": (0, 100),
    "webp_method": (0, 6),
    "hash_size": (4, 32),
    "hash_threshold": (0, 4096),
    "heartbeat_seconds": (0, 86400),
    "watchdog_seconds": (5, 3600),
    "restart_delay_seconds": (1, 3600),
    "cursor_mode": (0, 2),
    "idle_stop_delay_seconds": (0, 86400),
    "wake_settle_seconds": (0, 600),
    "retention_days": (1, 3650),
    "cleanup_interval_hours": (1, 720),
    "server_port": (1, 65535),
    "server_idle_seconds": (30, 86400),
    "vlm_timeout_seconds": (5, 3600),
    "vlm_max_tokens": (64, 32768),
    "summary_max_frames": (1, 300),
    "history_count": (0, 50),
    "history_max_age_minutes": (1, 1440),
    "samples_per_summary": (1, 10),
    "sheet_columns": (1, 10),
    "sheet_tile_width": (64, 4096),
    "sheet_gap_seconds": (0, 86400),
    "sheet_jpeg_quality": (1, 100),
}

# Scope of a change: the daemon reads its settings once at startup, the running
# web server allows a few to be re-read in place (the VLM and contact sheets).
DAEMON_RESTART = frozenset({
    "capture_source", "capture_width", "fps", "webp_quality", "webp_method", "hash_size",
    "hash_threshold", "heartbeat_seconds", "watchdog_seconds", "restart_delay_seconds",
    "cursor_mode", "pause_on_sleep", "pause_on_lock", "pause_on_screensaver", "pause_on_idle",
    "idle_stop_delay_seconds", "wake_settle_seconds", "retention_days", "cleanup_interval_hours",
    "notify_on_start", "daily_review",
})
SERVER_RESTART = frozenset({"server_port", "server_idle_seconds"})
# Read-only on the page: the data directory decides where config.json itself is.
READONLY = frozenset({"data_dir"})


class ConfigError(ValueError):
    """A config-page value that cannot be stored: wrong type, range or choice."""


def env_overrides() -> dict[str, str]:
    """Config fields currently forced by a RECALL_* variable: field -> variable."""
    return {name: var for var, name in _ENV.items() if os.environ.get(var) not in (None, "")}


def _coerce(name: str, raw, current):
    """`raw` from the config page as the type of the field it names."""
    if isinstance(current, bool):
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str) and raw.strip().lower() in _TRUE | _FALSE:
            return raw.strip().lower() in _TRUE
        raise ConfigError(f"{name} must be true or false")
    if isinstance(current, int):
        if isinstance(raw, bool) or not isinstance(raw, (int, str)):
            raise ConfigError(f"{name} must be a whole number")
        try:
            value = int(raw.strip()) if isinstance(raw, str) else raw
        except ValueError:
            raise ConfigError(f"{name} must be a whole number") from None
        low, high = _RANGES.get(name, (None, None))
        if low is not None and not low <= value <= high:
            raise ConfigError(f"{name} must be between {low} and {high}")
        return value
    if not isinstance(raw, str):
        raise ConfigError(f"{name} must be text")
    text = raw.strip()
    if name in CHOICES and text not in CHOICES[name]:
        raise ConfigError(f"{name} must be one of {', '.join(CHOICES[name])}")
    if name == "daily_review" and text and not _REVIEW_TIME.match(text):
        raise ConfigError("daily_review must look like HH:MM, or be empty")
    return text


@dataclass
class Config:
    """Everything the daemon, the web server and the summarizer need."""

    # storage location (empty = $XDG_DATA_HOME/wayland-recall)
    data_dir: str = ""

    # capture
    capture_source: str = "portal"  # "portal" | "testsrc" (debug, no screen sharing)
    capture_width: int = 1280  # videoscale target; height follows the aspect ratio
    fps: int = 1
    webp_quality: int = 72
    webp_method: int = 2  # libwebp effort 0..6: 0 fastest, 4-6 smallest files
    hash_size: int = 16  # 16 -> 256 bit dhash
    hash_threshold: int = 8  # hamming distance above which a frame counts as new
    heartbeat_seconds: int = 900  # save an unchanged frame at least this often
    watchdog_seconds: int = 25  # no frame for this long -> restart the pipeline
    restart_delay_seconds: int = 5
    cursor_mode: int = 0  # 0 = embedded when the portal supports it, else hidden

    # power / session resilience
    pause_on_sleep: bool = True
    pause_on_lock: bool = True
    pause_on_screensaver: bool = True
    pause_on_idle: bool = True
    idle_stop_delay_seconds: int = 120  # keep recording this long after idle starts
    wake_settle_seconds: int = 3  # wait before renegotiating after wake/unlock

    # retention
    retention_days: int = 14
    cleanup_interval_hours: int = 6

    # notifications
    notify_on_start: bool = True
    daily_review: str = "18:00"  # local HH:MM, empty disables the daily notification

    # web server (lazy: only while a review is open)
    server_port: int = 8765
    server_idle_seconds: int = 900

    # vision-language model (OpenAI compatible: Ollama, llama.cpp, OpenRouter, ...)
    vlm_base_url: str = "http://127.0.0.1:11434/v1"
    vlm_model: str = "qwen2.5vl:7b"
    vlm_api_key: str = ""
    vlm_timeout_seconds: int = 180
    vlm_max_tokens: int = 8192  # output budget per request; reasoning models burn it first

    # summarization
    summary_max_frames: int = 27  # frames sampled per block and sent to the VLM
    history_count: int = 5  # previous summaries used as text context
    history_max_age_minutes: int = 60  # context older than this is ignored
    samples_per_summary: int = 3  # sample screenshots kept per summary

    # contact sheets
    sheet_columns: int = 3
    sheet_tile_width: int = 640
    sheet_gap_seconds: int = 300  # a longer pause starts a new sheet group
    sheet_jpeg_quality: int = 82

    # ---- locations -------------------------------------------------------
    @property
    def root(self) -> Path:
        if self.data_dir:
            return Path(self.data_dir).expanduser()
        base = os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")
        return Path(base) / APP

    @property
    def config_path(self) -> Path:
        return self.root / "config.json"

    @property
    def db_path(self) -> Path:
        return self.root / "recall.db"

    @property
    def frames_dir(self) -> Path:
        return self.root / "frames"

    @property
    def sheets_dir(self) -> Path:
        return self.root / "sheets"

    @property
    def cache_dir(self) -> Path:
        return self.root / "cache"

    @property
    def samples_dir(self) -> Path:
        return self.root / "samples"

    @property
    def state_path(self) -> Path:
        return self.root / "state.json"

    @property
    def server_state_path(self) -> Path:
        return self.root / "server.json"

    @property
    def lock_path(self) -> Path:
        return self.root / "daemon.lock"

    def ensure_dirs(self) -> None:
        for path in (self.root, self.frames_dir, self.sheets_dir, self.cache_dir, self.samples_dir):
            path.mkdir(parents=True, exist_ok=True)

    # ---- load / save -----------------------------------------------------
    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        cfg = cls()
        target = path or cls().config_path
        if target.exists():
            try:
                raw = json.loads(target.read_text())
            except (OSError, ValueError) as exc:
                log.warning("ignoring unreadable %s: %s", target, exc)
                raw = {}
            known = {f.name for f in fields(cls)}
            cfg = cls(**{k: v for k, v in raw.items() if k in known})
        for env, name in _ENV.items():
            value = os.environ.get(env)
            if value in (None, ""):
                continue
            current = getattr(cfg, name)
            if isinstance(current, bool):
                setattr(cfg, name, value.lower() in ("1", "true", "yes", "on"))
            elif isinstance(current, int):
                try:
                    setattr(cfg, name, int(value))
                except ValueError:
                    log.warning("%s=%r is not a number, keeping %r", env, value, current)
            else:
                setattr(cfg, name, value)
        return cfg

    def save(self) -> None:
        write_json(self.config_path, asdict(self))

    def as_dict(self) -> dict:
        return asdict(self)

    # ---- config page -----------------------------------------------------
    def schema(self) -> list[dict]:
        """The config page's sections: every field with its type, value and help.

        The values are this instance's, the defaults a fresh `Config()`'s, and
        `env` names the RECALL_* variable that overrides a field (disabled on the
        page, since saving the file would not change what runs).
        """
        base = type(self)()
        locked = env_overrides()
        sections = []
        for section, names in SECTIONS:
            entries = []
            for name in names:
                value = getattr(self, name)
                entries.append({
                    "name": name,
                    "label": name.replace("_", " "),
                    "type": "bool" if isinstance(value, bool) else "int" if isinstance(value, int) else "string",
                    "value": value,
                    "default": getattr(base, name),
                    "hint": HINTS.get(name, ""),
                    "choices": list(CHOICES.get(name, ())),
                    "env": locked.get(name, ""),
                    "readonly": name in READONLY,
                    "restart": "daemon" if name in DAEMON_RESTART else "server" if name in SERVER_RESTART else "",
                })
            sections.append({"name": section, "fields": entries})
        return sections

    def apply(self, payload: dict) -> list[str]:
        """Validate a config-page payload, set the fields, return the changed names.

        Validation is all-or-nothing: nothing is set unless every value passes, so
        a rejected save never leaves a half-applied config behind. Raises
        `ConfigError` for an unknown, read-only, env-overridden or bad value.
        """
        known = {f.name for f in fields(self)}
        unknown = sorted(set(payload) - known)
        if unknown:
            raise ConfigError(f"unknown setting(s): {', '.join(unknown)}")
        locked = env_overrides()
        for name in payload:
            if name in READONLY:
                raise ConfigError(f"{name} is not editable here")
            if name in locked:
                raise ConfigError(f"{name} is set by {locked[name]} in the environment")
        coerced = {name: _coerce(name, raw, getattr(self, name)) for name, raw in payload.items()}
        before = asdict(self)
        for name, value in coerced.items():
            setattr(self, name, value)
        return sorted(name for name, value in asdict(self).items() if before[name] != value)


@dataclass
class DaemonState:
    """Runtime state written by the daemon, read by `status` and the web UI."""

    pid: int = 0
    state: str = "stopped"  # stopped | negotiating | recording | paused | retrying
    detail: str = ""
    restore_token: str = ""
    portal_version: int = 0
    last_frame_ts: float = 0.0
    frames_saved: int = 0
    paused_until: float = 0.0
    started_ts: float = 0.0
    updated_ts: float = 0.0


def write_json(path: Path, payload: dict) -> None:
    """Atomically replace `path` with `payload` (daemon- and server-writable)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path, default: dict | None = None) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return dict(default or {})


def read_state(cfg: Config) -> DaemonState:
    raw = read_json(cfg.state_path)
    known = {f.name for f in fields(DaemonState)}
    return DaemonState(**{k: v for k, v in raw.items() if k in known})


def write_state(cfg: Config, state: DaemonState) -> None:
    write_json(cfg.state_path, asdict(state))


def _check_sections() -> None:
    """Fail loudly if a new config field was left out of the config page."""
    named = {name for _, names in SECTIONS for name in names}
    missing = {f.name for f in fields(Config)} - named
    if missing:
        raise RuntimeError(f"SECTIONS omits config field(s): {', '.join(sorted(missing))}")


_check_sections()

"""Configuration, filesystem layout and persisted daemon state."""

from __future__ import annotations

import json
import logging
import os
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
    vlm_batch: int = 3  # contact sheets per VLM request

    # contact sheets
    sheet_columns: int = 3
    sheet_tile_width: int = 480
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
    def state_path(self) -> Path:
        return self.root / "state.json"

    @property
    def server_state_path(self) -> Path:
        return self.root / "server.json"

    @property
    def lock_path(self) -> Path:
        return self.root / "daemon.lock"

    def ensure_dirs(self) -> None:
        for path in (self.root, self.frames_dir, self.sheets_dir, self.cache_dir):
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

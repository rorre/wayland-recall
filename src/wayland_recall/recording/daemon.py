"""The recording daemon.

One GLib main loop ties everything together:
ScreenCast portal -> GStreamer pipeline -> perceptual dedup -> WebP + SQLite,
gated by logind/screen-saver signals and a stream watchdog, announced through
clickable desktop notifications.
"""

from __future__ import annotations

import fcntl
import logging
import os
import signal
import threading
import time
from datetime import datetime, timedelta

from gi.repository import Gio, GLib
from PIL import Image

from ..core import retention
from ..core.config import Config, read_state, write_state
from ..core.db import Store, connect
from ..core.launch import open_review
from . import capture, portal
from .notifications import ACTION_PAUSE, ACTION_RESUME, Notifier
from .power import PowerMonitor

log = logging.getLogger(__name__)

STATE_FLUSH_SECONDS = 30
TICK_SECONDS = 15


class Daemon:
    def __init__(self, cfg: Config, source: str | None = None, pattern: str = "ball"):
        self.cfg = cfg
        cfg.ensure_dirs()
        self.state = read_state(cfg)
        self.state.pid = os.getpid()
        self.state.started_ts = time.time()
        self.state.frames_saved = 0  # per run, not carried over from state.json
        self.store = Store(connect(cfg.db_path))
        self.conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.broker = portal.RequestBroker(self.conn)
        self.power = PowerMonitor(
            self.conn,
            on_sleep=self._on_sleep,
            on_lock=self._on_lock,
            on_idle=self._on_idle,
            on_screensaver=self._on_screensaver,
        )
        self.notifier = Notifier(self.conn, self._on_notification_action)
        self.source = source or cfg.capture_source
        self.test_pattern = pattern
        self.screencast: portal.ScreenCast | None = None
        self.pipeline: capture.CapturePipeline | None = None
        self.blockers: set[str] = set()
        self.last_hash = None
        self.last_saved_ts = 0.0
        self.frames_seen = 0
        self.skipped = 0
        self.gen = 0
        self.transitions: list[tuple[float, str, str]] = []
        self._restart_source = 0
        self._idle_source = 0
        self._daily_source = 0
        self._lock_handle = None
        self._setup_done = False
        self._last_state = ""
        self._last_detail = ""
        self._dirty = False
        self._loop = GLib.MainLoop()

    # ------------------------------------------------------------------
    # setup / main loop
    # ------------------------------------------------------------------
    def setup(self) -> None:
        if self._setup_done:
            return
        self._setup_done = True
        capture.init()
        self._acquire_lock()
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self._on_quit_signal)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self._on_quit_signal)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, self._on_usr1)
        self.power.start()
        log.info("recall daemon %s, data in %s", os.getpid(), self.cfg.root)
        log.info("session state: %s", self.power.state())
        self._cleanup()
        GLib.timeout_add_seconds(max(60, self.cfg.cleanup_interval_hours * 3600), self._cleanup_timer)
        self._schedule_daily_review()
        GLib.timeout_add_seconds(STATE_FLUSH_SECONDS, self._flush_timer)
        GLib.timeout_add_seconds(TICK_SECONDS, self._tick)
        self._set_state("starting")
        if self.cfg.notify_on_start:
            self._notify_recording()
        GLib.timeout_add(1500, self._initial_start)

    def run(self) -> int:
        self.setup()
        self.run_loop()
        return 0

    def run_loop(self) -> None:
        """Blocking part of `run()`, split out so the self test can drive setup first."""
        try:
            self._loop.run()
        finally:
            self._shutdown()

    def quit(self) -> None:
        self._loop.quit()

    def _shutdown(self) -> None:
        self._stop_capture("daemon exiting")
        if self._daily_source:
            GLib.source_remove(self._daily_source)
            self._daily_source = 0
        self.power.stop()
        self.broker.close()
        self._set_state("stopped")
        self._write_state()
        log.info("recall daemon stopped (%d frames saved this run)", self.state.frames_saved)

    def _acquire_lock(self) -> None:
        if self._lock_handle is not None:
            return
        handle = open(self.cfg.lock_path, "w")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit(f"another recall daemon is already running (lock: {self.cfg.lock_path})")
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        self._lock_handle = handle

    # ------------------------------------------------------------------
    # capture lifecycle
    # ------------------------------------------------------------------
    def _initial_start(self):
        self._start_capture()
        return GLib.SOURCE_REMOVE

    @property
    def blocked(self) -> bool:
        return bool(self.blockers) or self.paused()

    def paused(self) -> bool:
        return self.state.paused_until > time.time()

    def _start_capture(self) -> None:
        if self.blocked or self.cfg.capture_width <= 0:
            self._set_state("paused", ",".join(sorted(self.blockers)) or "paused by user")
            return
        if self.pipeline is not None or self.screencast is not None:
            return
        self.gen += 1
        generation = self.gen
        if self.source == "testsrc":
            self._launch_pipeline(None, generation)
            return
        self._set_state("negotiating")
        self.screencast = portal.ScreenCast(
            self.conn,
            self.broker,
            restore_token=self.state.restore_token,
            cursor_mode=self.cfg.cursor_mode,
        )
        self.screencast.start(
            on_ready=lambda node, props: self._portal_ready(generation, node, props),
            on_error=lambda error: self._portal_error(generation, error),
            on_token=self._remember_token,
            on_closed=lambda code, message: self._portal_closed(generation, message),
        )

    def _launch_pipeline(self, node_id: int | None, generation: int, source_size=None) -> None:
        if generation != self.gen:
            return
        pipeline = capture.CapturePipeline(
            self.cfg,
            node_id=node_id,
            source=self.source,
            pattern=self.test_pattern,
            source_size=source_size,
            on_frame=self._on_frame,
            on_failure=lambda reason: self._stream_failed(generation, reason),
        )
        if not pipeline.start():
            self.pipeline = None
            self._teardown_portal()
            self._schedule_restart()
            return
        self.pipeline = pipeline
        self._set_state("recording")
        size = pipeline.target_size() or source_size or "source"
        log.info("capturing at %d fps, %s px wide", self.cfg.fps, size)

    def _stop_capture(self, reason: str) -> None:
        self.gen += 1
        if self._restart_source:
            GLib.source_remove(self._restart_source)
            self._restart_source = 0
        if self.pipeline is not None:
            self.pipeline.stop()
            self.pipeline = None
        self._teardown_portal()
        if reason:
            log.info("capture stopped: %s", reason)

    def _teardown_portal(self) -> None:
        if self.screencast is not None:
            self.screencast.close()
            self.screencast = None

    def _portal_ready(self, generation: int, node_id: int, props: dict) -> None:
        if generation != self.gen:
            self._teardown_portal()
            return
        if self.screencast is not None:
            self.state.portal_version = self.screencast.version
        size = props.get("size")
        if isinstance(size, (list, tuple)) and len(size) == 2:
            self._launch_pipeline(node_id, generation, (int(size[0]), int(size[1])))
        else:
            self._launch_pipeline(node_id, generation)

    def _portal_error(self, generation: int, error: portal.PortalError) -> None:
        if generation != self.gen:
            return
        had_token = bool(self.state.restore_token)
        self.screencast = None
        if error.cancelled:
            self._set_state("denied", "screen sharing was declined")
            log.warning("screen sharing was declined; capture stays off until the daemon restarts")
            return
        if had_token:
            # The saved token was refused: drop it and negotiate once more so the
            # user gets asked exactly once instead of on every retry.
            log.warning("restore token was rejected (%s); asking again", error)
            self._remember_token("")
        self._set_state("retrying", str(error))
        self._schedule_restart()

    def _portal_closed(self, generation: int, message: str) -> None:
        if generation != self.gen:
            return
        self._stop_capture(f"portal session closed: {message}")
        self._set_state("retrying", message)
        self._schedule_restart()

    def _stream_failed(self, generation: int, reason: str) -> None:
        if generation != self.gen:
            return
        log.warning("stream failed: %s", reason)
        self.pipeline = None
        self._teardown_portal()
        self._set_state("retrying", reason)
        self._schedule_restart()

    def _schedule_restart(self, delay: float | None = None) -> None:
        if self._restart_source:
            return
        wait = self.cfg.restart_delay_seconds if delay is None else delay
        log.info("restarting capture in %.1fs", wait)
        self._restart_source = GLib.timeout_add(max(100, int(wait * 1000)), self._restart_now)

    def _restart_now(self):
        self._restart_source = 0
        if self.blocked:
            self._set_state("paused", ",".join(sorted(self.blockers)))
            return GLib.SOURCE_REMOVE
        self._start_capture()
        return GLib.SOURCE_REMOVE

    def _remember_token(self, token: str) -> None:
        if token == self.state.restore_token:
            return
        self.state.restore_token = token
        self._write_state()
        log.info("restore token %s", "rotated and saved" if token else "dropped")

    # ------------------------------------------------------------------
    # frames
    # ------------------------------------------------------------------
    def _on_frame(self, image, width: int, height: int) -> None:
        """Runs on the GStreamer streaming thread: hash, dedup, save, record."""
        import imagehash  # lazy: keeps numpy out of the process until capture starts

        now = time.time()
        self.frames_seen += 1
        # Hash a quarter-size copy: ~2.5x cheaper than hashing the full frame
        # (0.9 ms vs 2.7 ms); the signature differs by at most 8 bits, the same
        # order as the duplicate threshold, and is always produced the same way.
        src_w, src_h = image.size
        try:
            small = image.reduce(4)
        except (ValueError, OSError):
            small = image.resize(
                (max(1, src_w // 4), max(1, src_h // 4)), Image.Resampling.BOX
            )
        digest = imagehash.dhash(small, hash_size=self.cfg.hash_size)
        if self.last_hash is not None:
            distance = int(digest - self.last_hash)
            if distance <= self.cfg.hash_threshold and (now - self.last_saved_ts) < self.cfg.heartbeat_seconds:
                self.skipped += 1
                return
        local = datetime.fromtimestamp(now)
        directory = self.cfg.frames_dir / local.strftime("%Y/%m/%d")
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{local.strftime('%H%M%S')}-{str(digest)[:8]}.webp"
        try:
            image.save(
                str(target), "WEBP",
                quality=int(self.cfg.webp_quality), method=int(self.cfg.webp_method),
            )
            size = target.stat().st_size
        except (OSError, ValueError) as exc:
            log.error("cannot write %s: %s", target, exc)
            return
        self.store.add_frame(now, str(target), str(digest), width, height, size)
        self.last_hash = digest
        self.last_saved_ts = now
        self.state.frames_saved += 1
        self.state.last_frame_ts = now
        self._dirty = True

    # ------------------------------------------------------------------
    # power / session
    # ------------------------------------------------------------------
    def _set_blocker(self, name: str, active: bool) -> None:
        if active == (name in self.blockers):
            return
        if active:
            self.blockers.add(name)
        else:
            self.blockers.discard(name)
        log.info("%s %s; blockers=%s", name, "on" if active else "off", sorted(self.blockers) or "none")
        if self.blockers:
            self._stop_capture(", ".join(sorted(self.blockers)))
            self._set_state("paused", ",".join(sorted(self.blockers)))
        else:
            self._schedule_restart(self.cfg.wake_settle_seconds)

    def _on_sleep(self, active: bool) -> None:
        if self.cfg.pause_on_sleep:
            self._set_blocker("sleep", active)
        if active:
            self._write_state()

    def _on_lock(self, locked: bool) -> None:
        if self.cfg.pause_on_lock:
            self._set_blocker("lock", locked)

    def _on_screensaver(self, active: bool) -> None:
        if self.cfg.pause_on_screensaver:
            self._set_blocker("screensaver", active)

    def _on_idle(self, idle: bool) -> None:
        if not self.cfg.pause_on_idle:
            return
        if idle:
            if self.cfg.idle_stop_delay_seconds <= 0:
                self._set_blocker("idle", True)
            elif not self._idle_source:
                self._idle_source = GLib.timeout_add_seconds(
                    self.cfg.idle_stop_delay_seconds, self._idle_stop
                )
        else:
            if self._idle_source:
                GLib.source_remove(self._idle_source)
                self._idle_source = 0
            self._set_blocker("idle", False)

    def _idle_stop(self):
        self._idle_source = 0
        self._set_blocker("idle", True)
        return GLib.SOURCE_REMOVE

    def _pause(self, seconds: float) -> None:
        self.state.paused_until = time.time() + seconds
        self._stop_capture("paused by user")
        self._set_state("paused", f"user pause until {datetime.fromtimestamp(self.state.paused_until):%H:%M}")
        self._write_state()

    def _resume(self) -> None:
        self.state.paused_until = 0.0
        self._set_state("resuming")
        self._schedule_restart(1.0)

    # ------------------------------------------------------------------
    # timeout callbacks
    # ------------------------------------------------------------------
    def _tick(self):
        if self.state.paused_until and self.state.paused_until <= time.time():
            self.state.paused_until = 0.0
            log.info("user pause expired")
            self._schedule_restart(1.0)
        elif not self.blocked and self.pipeline is None and not self._restart_source:
            log.warning("capture should be running but is not; starting it")
            self._start_capture()
        self._flush_state()
        return GLib.SOURCE_CONTINUE

    def _flush_timer(self):
        self._flush_state()
        return GLib.SOURCE_CONTINUE

    def _flush_state(self) -> None:
        if not self._dirty:
            return
        self.state.updated_ts = time.time()
        self._dirty = False
        self._write_state()

    def _cleanup(self) -> retention.RetentionReport:
        report = retention.purge(self.store, self.cfg, self.cfg.retention_days)
        if report.frames or report.sheets:
            log.info(
                "retention (%.0f days): removed %d frames (%.1f MB) and %d sheets",
                self.cfg.retention_days, report.frames, report.freed_bytes / 1e6, report.sheets,
            )
        return report

    def _cleanup_timer(self):
        self._cleanup()
        return GLib.SOURCE_CONTINUE

    # ------------------------------------------------------------------
    # notifications
    # ------------------------------------------------------------------
    def _actions(self) -> list[tuple[str, str]]:
        if self.paused():
            return [("default", "Open timeline"), (ACTION_RESUME, "Resume recording")]
        return [("default", "Open timeline"), (ACTION_PAUSE, "Pause 30 min")]

    def _notify_recording(self) -> None:
        stats = self.store.stats()
        body = f"{stats['frames']} frames and {stats['summaries']} summaries stored"
        if self.power.idle:
            body += " (session is idle)"
        self.notifier.notify("Recall is recording", body, actions=self._actions(), timeout_ms=8000)

    def _on_notification_action(self, action: str) -> None:
        if action == ACTION_PAUSE:
            self._pause(30 * 60)
            self.notifier.notify("Recall paused", "Recording resumes in 30 minutes", actions=[(ACTION_RESUME, "Resume")])
        elif action == ACTION_RESUME:
            self._resume()
            self.notifier.notify("Recall resumed", "Recording again", actions=self._actions())
        else:
            self._open_review()

    def _open_review(self) -> None:
        """Make sure the lazy web server runs and open it — off the main loop."""
        threading.Thread(target=self._open_review_worker, daemon=True).start()

    def _open_review_worker(self) -> None:
        try:
            url = open_review(self.cfg)
            log.info("review UI opened at %s", url)
        except Exception:
            log.exception("could not open the review UI")

    def _schedule_daily_review(self) -> None:
        if not self.cfg.daily_review:
            return
        delay = self._seconds_until(self.cfg.daily_review)
        if delay <= 0:
            return
        self._daily_source = GLib.timeout_add_seconds(delay, self._daily_review)

    @staticmethod
    def _seconds_until(clock: str) -> int:
        try:
            hour, minute = (int(part) for part in clock.split(":", 1))
        except ValueError:
            log.warning("daily_review %r is not HH:MM; disabling", clock)
            return 0
        now = datetime.now()
        target = now.replace(hour=hour % 24, minute=minute % 60, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return max(60, int((target - now).total_seconds()))

    def _daily_review(self):
        since = float(self.store.get_meta("last_review_ts", "0") or 0.0)
        frames = self.store.frame_count(since=since) if since else self.store.frame_count()
        self.notifier.notify(
            "Daily review ready",
            f"{frames} frames recorded since the last review — open the timeline to catch up",
            actions=self._actions(),
            timeout_ms=0,
        )
        self.store.set_meta("last_review_ts", str(time.time()))
        self._schedule_daily_review()
        return GLib.SOURCE_REMOVE

    # ------------------------------------------------------------------
    # signals
    # ------------------------------------------------------------------
    def _on_usr1(self):
        log.info("SIGUSR1: review requested")
        self.notifier.notify(
            "Recall review",
            "Open the timeline to browse the capture and summarize it",
            actions=self._actions(),
            timeout_ms=15_000,
        )
        self._open_review()
        return GLib.SOURCE_CONTINUE

    def _on_quit_signal(self):
        log.info("stopping on signal")
        self.quit()
        return GLib.SOURCE_REMOVE

    # ------------------------------------------------------------------
    # state file
    # ------------------------------------------------------------------
    def _set_state(self, state: str, detail: str = "") -> None:
        changed = state != self._last_state
        if changed or detail != self._last_detail:
            self.transitions.append((time.monotonic(), state, detail))
        if changed:
            log.info("state -> %s%s", state, f" ({detail})" if detail else "")
        self._last_state, self._last_detail = state, detail
        self.state.state = state
        self.state.detail = detail
        self.state.updated_ts = time.time()
        self._dirty = False
        self._write_state()

    def _write_state(self) -> None:
        try:
            write_state(self.cfg, self.state)
        except OSError as exc:
            log.debug("cannot write %s: %s", self.cfg.state_path, exc)


# ----------------------------------------------------------------------
# self test: drives the real daemon against videotestsrc
# ----------------------------------------------------------------------
def selftest(cfg: Config, pattern: str = "ball", report=print) -> int:
    """Exercise capture, dedup, lock/sleep teardown and the stream watchdog.

    Uses videotestsrc (no portal, no screen sharing dialog) but the production
    code paths for the state machine, the frame handler and the pipeline.
    """
    cfg.capture_source = "testsrc"
    cfg.notify_on_start = False
    cfg.daily_review = ""
    cfg.watchdog_seconds = 5
    cfg.restart_delay_seconds = 2
    cfg.wake_settle_seconds = 1
    cfg.heartbeat_seconds = 3600
    cfg.retention_days = 1

    results: list[tuple[str, bool, str]] = []
    daemon = Daemon(cfg, source="testsrc", pattern=pattern)
    start = time.monotonic()

    def since() -> float:
        return round(time.monotonic() - start, 1)

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, bool(ok), detail))
        report(f"  [{'PASS' if ok else 'FAIL'}] {name} {detail}".rstrip())

    def step(delay: float, action):
        GLib.timeout_add(int(delay * 1000), action)

    def s_started():
        check("capture starts (videotestsrc -> appsink)", daemon.pipeline is not None and daemon.pipeline.running,
              f"state={daemon.state.state}")
        check("frames reach Python at ~1 fps", 3 <= daemon.frames_seen <= 25, f"seen={daemon.frames_seen} in {since()}s")

    def s_lock():
        daemon._on_lock(True)
        check("lock tears the stream down", daemon.pipeline is None and daemon.screencast is None,
              f"state={daemon.state.state}")
        check("recording paused while locked", daemon.state.state == "paused", daemon.state.detail)

    def s_unlock():
        daemon._on_lock(False)

    def s_after_unlock():
        check("capture resumes after unlock", daemon.pipeline is not None, f"state={daemon.state.state}")

    def s_sleep():
        daemon._on_sleep(True)
        check("sleep tears the stream down", daemon.pipeline is None and daemon.blockers == {"sleep"},
              f"state={daemon.state.state}, blockers={sorted(daemon.blockers)}")
        daemon._on_sleep(False)

    def s_after_sleep():
        check("capture resumes after wake", daemon.pipeline is not None, f"state={daemon.state.state}")
        from gi.repository import Gst

        daemon._first_pipeline = daemon.pipeline
        # Freeze the stream without tearing it down: the watchdog has to notice.
        daemon.pipeline._pipeline.set_state(Gst.State.PAUSED)

    def s_watchdog():
        restarted = daemon.pipeline is not None and daemon.pipeline is not getattr(daemon, "_first_pipeline", None)
        check("stream watchdog restarts a stalled stream", restarted,
              f"state={daemon.state.state}, frames={daemon.frames_seen}")

    def s_finish():
        daemon._stop_capture("self test finished")
        static = pattern == "black"
        dedup_ok = daemon.state.frames_saved <= 2 if static else daemon.state.frames_saved < daemon.frames_seen
        check(
            "dedup stores only changed frames",
            dedup_ok,
            f"saved={daemon.state.frames_saved} skipped={daemon.skipped} seen={daemon.frames_seen}",
        )
        check("frames are recorded in the database", daemon.store.frame_count() == daemon.state.frames_saved,
              f"db={daemon.store.frame_count()}")
        states = [s for _t, s, _d in daemon.transitions]
        check("state machine saw recording/paused transitions",
              "recording" in states and "paused" in states, ",".join(states))
        rss = int(open(f"/proc/{os.getpid()}/status").read().split("VmRSS:")[1].split()[0]) // 1024
        report(f"  rss={rss} MB  frames={daemon.frames_seen} saved={daemon.state.frames_saved}")
        daemon.quit()
        return GLib.SOURCE_REMOVE

    report(f"self test: source=videotestsrc pattern={pattern} data={cfg.root}")
    daemon.setup()
    step(4, s_started)
    step(6, s_lock)
    step(8, s_unlock)
    step(11, s_after_unlock)
    step(13, s_sleep)
    step(16, s_after_sleep)
    step(26, s_watchdog)
    step(28, s_finish)
    daemon.run_loop()
    failed = [name for name, ok, _detail in results if not ok]
    report(f"self test: {len(results) - len(failed)}/{len(results)} checks passed")
    for name in failed:
        report(f"  failed: {name}")
    return 1 if failed else 0

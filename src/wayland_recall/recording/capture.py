"""GStreamer capture: pipewiresrc -> videorate -> videoscale -> appsink.

Throttling to N fps and downscaling happen inside GStreamer (videorate /
videoscale), so Python only ever sees small, already rate-limited frames.
"""

from __future__ import annotations

import logging
import time

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstApp", "1.0")

from gi.repository import GLib, Gst, GstApp  # noqa: E402
from PIL import Image  # noqa: E402

log = logging.getLogger(__name__)

_initialised = False

TESTSRC_SIZE = (1920, 1080)


def init() -> None:
    global _initialised
    if not _initialised:
        Gst.init(None)
        _initialised = True


class CapturePipeline:
    """Owns one live GStreamer pipeline and hands raw frames to a callback.

    `on_frame(image, width, height) -> bool` runs on the GStreamer streaming
    thread; `on_failure(reason)` runs on the GLib main loop.
    """

    def __init__(
        self,
        cfg,
        node_id: int | None = None,
        source: str = "portal",
        pattern: str = "smpte",
        source_size: tuple[int, int] | None = None,
        on_frame=None,
        on_failure=None,
    ):
        self.cfg = cfg
        self.node_id = node_id
        self.source = source
        self.pattern = pattern
        self.source_size = source_size or (TESTSRC_SIZE if source == "testsrc" else None)
        self.on_frame = on_frame
        self.on_failure = on_failure
        self._pipeline: Gst.Pipeline | None = None
        self._sink = None
        self._bus = None
        self._watch_source = 0
        self._running = False
        self._fail_reported = False
        self._pending_report = False
        self._last_pts: int | None = None
        self._last_sample = 0.0
        self._handler_errors = 0
        # Safety valve in front of the Python callback: GStreamer already
        # throttles via videorate, this only guards against a misbehaving source.
        self._min_delta_ns = int(0.9 * Gst.SECOND / max(1, cfg.fps))
        self.frames = 0

    # ---- lifecycle -------------------------------------------------------
    def target_size(self) -> tuple[int, int] | None:
        """Even, never-upscaled target size, or None when the source size is unknown."""
        if not self.source_size:
            return None
        src_w, src_h = (max(1, int(v)) for v in self.source_size)
        width = max(2, min(int(self.cfg.capture_width), src_w))
        width -= width % 2
        height = max(2, round(width * src_h / src_w))
        height -= height % 2
        return width, height

    def launch_string(self) -> str:
        cfg = self.cfg
        if self.source == "testsrc":
            width, height = self.source_size or TESTSRC_SIZE
            head = (
                f"videotestsrc is-live=true pattern={self.pattern} ! "
                f"video/x-raw,width={width},height={height},framerate=60/1 ! "
            )
        else:
            head = f"pipewiresrc path={self.node_id} ! "
        size = self.target_size()
        if size:
            # Both dimensions are pinned: videoscale cannot derive the height on
            # its own for a portal stream (a width-only caps filter makes
            # videoscale overflow while computing the output size).
            scale_caps = (
                f"video/x-raw,width={size[0]},height={size[1]},"
                f"pixel-aspect-ratio=1/1,framerate={cfg.fps}/1"
            )
        else:
            # No size from the portal: keep the source resolution, only throttle.
            log.warning(
                "the portal did not report the stream size; frames stay at the source "
                "resolution (%d fps)", cfg.fps,
            )
            scale_caps = f"video/x-raw,framerate={cfg.fps}/1"
        return (
            head
            + "queue max-size-buffers=2 max-size-bytes=0 max-size-time=0 leaky=downstream ! "
            # videorate runs before videoconvert/videoscale so the expensive
            # elements only ever see cfg.fps frames per second.
            + "videorate ! videoscale ! "
            + f"capsfilter name=scale caps={scale_caps} ! "
            + "videoconvert ! capsfilter name=fmt caps=video/x-raw,format=RGB ! "
            + "appsink name=framesink emit-signals=true max-buffers=1 drop=true sync=false"
        )

    def start(self) -> bool:
        init()
        text = self.launch_string()
        try:
            pipeline = Gst.parse_launch(text)
        except GLib.Error as exc:
            self._report(f"pipeline could not be built: {exc.message}")
            return False
        sink = pipeline.get_by_name("framesink")
        if sink is None:
            self._report("no appsink in the pipeline")
            return False
        sink.connect("new-sample", self._on_sample)
        bus = pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_message)
        self._pipeline, self._sink, self._bus = pipeline, sink, bus
        self._running = True
        self._last_sample = time.monotonic()
        self._pipeline.set_state(Gst.State.PLAYING)
        self._watch_source = GLib.timeout_add_seconds(
            max(1, min(5, self.cfg.watchdog_seconds // 3)), self._watchdog
        )
        log.debug("capture pipeline started: %s", text)
        return True

    def stop(self) -> None:
        self._running = False
        if self._watch_source:
            GLib.source_remove(self._watch_source)
            self._watch_source = 0
        pipeline, sink, bus = self._pipeline, self._sink, self._bus
        self._pipeline = self._sink = self._bus = None
        if sink is not None:
            try:
                sink.disconnect_by_func(self._on_sample)
            except (TypeError, RuntimeError):
                pass
        if bus is not None:
            try:
                bus.disconnect_by_func(self._on_message)
                bus.remove_signal_watch()
            except (TypeError, RuntimeError):
                pass
        if pipeline is not None:
            pipeline.set_state(Gst.State.NULL)
        self._last_pts = None

    @property
    def running(self) -> bool:
        return self._running

    # ---- frames ----------------------------------------------------------
    def _on_sample(self, sink):
        if not self._running:
            return Gst.FlowReturn.DROP
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.DROP
        buffer = sample.get_buffer()
        pts = buffer.pts
        self._last_sample = time.monotonic()
        if (
            pts != Gst.CLOCK_TIME_NONE
            and self._last_pts is not None
            and pts > self._last_pts
            and (pts - self._last_pts) < self._min_delta_ns
        ):
            return Gst.FlowReturn.OK
        try:
            structure = sample.get_caps().get_structure(0)
            width = structure.get_value("width")
            height = structure.get_value("height")
            ok, info = buffer.map(Gst.MapFlags.READ)
            if not ok:
                raise RuntimeError("buffer could not be mapped")
            try:
                data = bytes(info.data)
            finally:
                buffer.unmap(info)
            image = Image.frombuffer("RGB", (width, height), data, "raw", "RGB", 0, 1)
            self.frames += 1
            if self.on_frame is not None:
                self.on_frame(image, width, height)
            self._handler_errors = 0
        except Exception:
            self._handler_errors += 1
            log.exception("frame handling failed (%s in a row)", self._handler_errors)
            if self._handler_errors >= 3:
                # Must not tear the pipeline down from the streaming thread.
                self._schedule_report("frame handler keeps failing")
                return Gst.FlowReturn.EOS
        if pts != Gst.CLOCK_TIME_NONE:
            self._last_pts = pts
        return Gst.FlowReturn.OK

    # ---- failure detection ----------------------------------------------
    def _on_message(self, bus, message):
        kind = message.type
        if kind == Gst.MessageType.ERROR:
            err, debug = message.parse_error()
            self._report(f"stream error: {err.message}")
            log.warning("gstreamer detail: %s", " | ".join((debug or "").splitlines())[:400])
        elif kind == Gst.MessageType.EOS:
            self._report("stream ended")
        elif kind == Gst.MessageType.WARNING:
            err, _debug = message.parse_warning()
            log.debug("gstreamer warning: %s", err.message)

    def _watchdog(self):
        if not self._running:
            return GLib.SOURCE_REMOVE
        idle = time.monotonic() - self._last_sample
        if idle > self.cfg.watchdog_seconds:
            self._report(f"no frame for {idle:.0f}s")
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _schedule_report(self, reason: str) -> None:
        """Report a failure from the streaming thread via the main loop."""
        if self._fail_reported or self._pending_report:
            return
        self._pending_report = True
        GLib.idle_add(self._report_idle, reason)

    def _report_idle(self, reason):
        self._pending_report = False
        self._report(reason)
        return GLib.SOURCE_REMOVE

    def _report(self, reason: str) -> None:
        if self._fail_reported:
            return
        self._fail_reported = True
        log.warning("capture stream failing: %s", reason)
        self.stop()
        if self.on_failure is not None:
            self.on_failure(reason)

"""Power and session signals.

logind lives on the **system** bus (`PrepareForSleep`, the session's
`LockedHint`/`IdleHint`), screen savers and notifications live on the **session**
bus. The daemon uses these to tear the capture stream down before the machine
sleeps or the screen locks — and to notice when it should come back.

Every read is asynchronous, so a slow or absent bus can never block the main
loop. A periodic re-read backs up the signals for session managers that do not
emit `PropertiesChanged` reliably.
"""

from __future__ import annotations

import logging

from gi.repository import Gio, GLib

log = logging.getLogger(__name__)

LOGIN1_NAME = "org.freedesktop.login1"
LOGIN1_PATH = "/org/freedesktop/login1"
LOGIN1_MANAGER = "org.freedesktop.login1.Manager"
LOGIN1_SESSION = "org.freedesktop.login1.Session"
PROPERTIES = "org.freedesktop.DBus.Properties"

SCREENSAVER_IFACES = (
    ("org.freedesktop.ScreenSaver", "/ScreenSaver"),
    ("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver"),
    ("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver"),
)

POLL_SECONDS = 20
READ_TIMEOUT_MS = 2000


class PowerMonitor:
    """Turns D-Bus signals into `on_sleep(bool)`, `on_lock(bool)`, `on_idle(bool)`,
    `on_screensaver(bool)` callbacks. `True` always means "entering the state".
    """

    def __init__(
        self,
        session_conn: Gio.DBusConnection,
        on_sleep=None,
        on_lock=None,
        on_idle=None,
        on_screensaver=None,
        poll_seconds: int = POLL_SECONDS,
    ):
        self._session_conn = session_conn
        self._system_conn: Gio.DBusConnection | None = None
        self._on_sleep = on_sleep
        self._on_lock = on_lock
        self._on_idle = on_idle
        self._on_screensaver = on_screensaver
        self._subs: list[tuple[Gio.DBusConnection, int]] = []
        self._session: str | None = None
        self._poll_source = 0
        self.poll_seconds = poll_seconds
        self.locked = False
        self.idle = False
        self.screensaver_active = False
        self.login1_available = False

    # ---- wiring ---------------------------------------------------------
    def start(self) -> None:
        try:
            self._system_conn = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        except GLib.Error as exc:
            log.warning("no system bus (%s): sleep/lock detection is disabled", exc.message)
        if self._system_conn is not None:
            self._resolve_session()
            self._subscribe(
                self._system_conn, LOGIN1_NAME, LOGIN1_MANAGER, "PrepareForSleep", LOGIN1_PATH,
                lambda params: self._emit(self._on_sleep, bool(params.unpack()[0])),
            )
            if self._session:
                self._subscribe(
                    self._system_conn, None, PROPERTIES, "PropertiesChanged", None,
                    self._properties_changed, arg0=LOGIN1_SESSION,
                )
        for iface, path in SCREENSAVER_IFACES:
            self._subscribe(
                self._session_conn, iface, iface, "ActiveChanged", path,
                lambda params: self._set_screensaver(bool(params.unpack()[0])),
            )
        self.refresh()
        if self.poll_seconds > 0:
            self._poll_source = GLib.timeout_add_seconds(self.poll_seconds, self._poll)

    def _subscribe(self, conn, sender, iface, member, path, handler, arg0=None) -> None:
        def callback(connection, sender_name, object_path, interface, signal, params, data):
            try:
                handler(params)
            except Exception:  # a broken signal must never kill the daemon
                log.exception("power signal handler failed (%s.%s)", interface, signal)

        self._subs.append(
            (conn, conn.signal_subscribe(sender, iface, member, path, arg0, Gio.DBusSignalFlags.NONE, callback, None))
        )

    def _resolve_session(self) -> None:
        try:
            reply = self._system_conn.call_sync(
                LOGIN1_NAME, LOGIN1_PATH, LOGIN1_MANAGER, "GetSession",
                GLib.Variant("(s)", ("auto",)), None, Gio.DBusCallFlags.NONE, READ_TIMEOUT_MS, None,
            )
            self._session = reply.unpack()[0]
            self.login1_available = True
            log.info("logind session: %s", self._session)
        except GLib.Error as exc:
            log.warning("logind does not know this session (%s): lock/idle hints are unavailable", exc.message)

    # ---- reads ----------------------------------------------------------
    def refresh(self) -> None:
        """Re-read the hints (also used as the poll fallback)."""
        if self._system_conn is not None and self._session:
            self._read_bool(self._session, LOGIN1_SESSION, "LockedHint", self._remember_locked)
            self._read_bool(self._session, LOGIN1_SESSION, "IdleHint", self._remember_idle)
        self._read_screensaver(0)

    def _read_bool(self, path: str, iface: str, name: str, remember) -> None:
        def done(conn, result):
            try:
                value = conn.call_finish(result).unpack()[0]
            except GLib.Error as exc:
                log.debug("cannot read %s.%s: %s", iface, name, exc.message)
                return
            value = value.unpack() if isinstance(value, GLib.Variant) else value
            remember(bool(value))

        self._system_conn.call(
            LOGIN1_NAME, path, PROPERTIES, "Get", GLib.Variant("(ss)", (iface, name)),
            None, Gio.DBusCallFlags.NONE, READ_TIMEOUT_MS, None, done,
        )

    def _read_screensaver(self, index: int) -> None:
        if index >= len(SCREENSAVER_IFACES):
            return
        iface, path = SCREENSAVER_IFACES[index]

        def done(conn, result):
            try:
                active = bool(conn.call_finish(result).unpack()[0])
            except GLib.Error:
                self._read_screensaver(index + 1)
                return
            self._set_screensaver(active)

        self._session_conn.call(
            iface, path, iface, "GetActive", None, None, Gio.DBusCallFlags.NONE,
            READ_TIMEOUT_MS, None, done,
        )

    # ---- state ----------------------------------------------------------
    def _properties_changed(self, params) -> None:
        _iface, changed, _invalidated = params.unpack()
        if "LockedHint" in changed:
            self._remember_locked(bool(changed["LockedHint"].unpack()))
        if "IdleHint" in changed:
            self._remember_idle(bool(changed["IdleHint"].unpack()))

    def _remember_locked(self, locked: bool) -> None:
        if locked == self.locked:
            return
        self.locked = locked
        log.info("session %s", "locked" if locked else "unlocked")
        self._emit(self._on_lock, locked)

    def _remember_idle(self, idle: bool) -> None:
        if idle == self.idle:
            return
        self.idle = idle
        log.info("session %s", "idle" if idle else "active")
        self._emit(self._on_idle, idle)

    def _set_screensaver(self, active: bool) -> None:
        if active == self.screensaver_active:
            return
        self.screensaver_active = active
        log.info("screen saver %s", "active" if active else "inactive")
        self._emit(self._on_screensaver, active)

    def _poll(self):
        self.refresh()
        return GLib.SOURCE_CONTINUE

    def stop(self) -> None:
        if self._poll_source:
            GLib.source_remove(self._poll_source)
            self._poll_source = 0
        for conn, subscription in self._subs:
            conn.signal_unsubscribe(subscription)
        self._subs.clear()

    @staticmethod
    def _emit(handler, value: bool) -> None:
        if handler is not None:
            handler(value)

    def state(self) -> dict:
        return {
            "locked": self.locked,
            "idle": self.idle,
            "screensaver": self.screensaver_active,
            "login1": self.login1_available,
            "session": self._session or "",
        }

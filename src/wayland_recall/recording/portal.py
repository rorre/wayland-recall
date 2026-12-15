"""org.freedesktop.portal.ScreenCast negotiation over Gio's D-Bus API.

The portal hands out a PipeWire node id plus a persistent restore token
(``persist_mode=2``). Everything here is asynchronous on the GLib main loop so
the daemon never blocks and never needs a second thread.
"""

from __future__ import annotations

import logging
import secrets

from gi.repository import Gio, GLib

log = logging.getLogger(__name__)

PORTAL_NAME = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST = "org.freedesktop.portal.ScreenCast"
REQUEST = "org.freedesktop.portal.Request"
SESSION = "org.freedesktop.portal.Session"

SOURCE_MONITOR = 1
CURSOR_HIDDEN = 1
CURSOR_EMBEDDED = 2
PERSIST_PERSISTENT = 2

RESPONSE_SUCCESS = 0
RESPONSE_CANCELLED = 1

# ScreenCast portal version that introduced persist_mode / a string restore token.
VERSION_PERSIST = 2
VERSION_RESTORE_TOKEN = 3

REQUEST_TIMEOUT_MS = 120_000


class PortalError(Exception):
    def __init__(self, message: str, response: int | None = None):
        super().__init__(message)
        self.response = response

    @property
    def cancelled(self) -> bool:
        return self.response == RESPONSE_CANCELLED


def _variant(value):
    if isinstance(value, GLib.Variant):
        return value
    if isinstance(value, bool):
        return GLib.Variant("b", value)
    if isinstance(value, int):
        return GLib.Variant("u", value)
    return GLib.Variant("s", str(value))


class RequestBroker:
    """Routes ``org.freedesktop.portal.Request.Response`` signals to waiters.

    One subscription for the whole interface instead of one per predicted
    request path: the portal is allowed to answer before we learn the handle
    path from the method reply, and a per-path subscription would lose that race.
    """

    def __init__(self, conn: Gio.DBusConnection):
        self._waiters: dict[str, tuple] = {}
        self._early: dict[str, tuple[int, dict]] = {}
        self._sub = conn.signal_subscribe(
            None, REQUEST, "Response", None, None, Gio.DBusSignalFlags.NONE, self._on_response, None
        )

    def _on_response(self, conn, sender, path, iface, member, params, data):
        response, results = params.unpack()
        entry = self._waiters.pop(path, None)
        if entry is None:
            self._early[path] = (response, results)
            return
        callback, source = entry
        GLib.source_remove(source)
        callback(response, results)

    def _on_timeout(self, path):
        entry = self._waiters.pop(path, None)
        if entry is not None:
            entry[0](None, {})
        return GLib.SOURCE_REMOVE

    def wait(self, path: str, callback, timeout_ms: int = REQUEST_TIMEOUT_MS) -> None:
        """`callback(response:int|None, results:dict)`; response None means timeout."""
        early = self._early.pop(path, None)
        if early is not None:
            callback(*early)
            return
        source = GLib.timeout_add(timeout_ms, self._on_timeout, path)
        self._waiters[path] = (callback, source)

    def close(self) -> None:
        for _callback, source in self._waiters.values():
            GLib.source_remove(source)
        self._waiters.clear()


class ScreenCast:
    """One ScreenCast session. Close it to release the stream, keep the token."""

    def __init__(
        self,
        conn: Gio.DBusConnection,
        broker: RequestBroker,
        restore_token: str = "",
        cursor_mode: int = 0,
    ):
        self._conn = conn
        self._broker = broker
        self._restore_token = restore_token or ""
        self._cursor_mode = cursor_mode
        self._on_ready = None
        self._on_error = None
        self._on_token = None
        self._on_closed = None
        self._session: str | None = None
        self._closed_sub: int | None = None
        self._finished = False
        self.version = 0

    # ---- public API ------------------------------------------------------
    @property
    def session_path(self) -> str | None:
        return self._session

    def start(self, on_ready, on_error, on_token=None, on_closed=None) -> None:
        """Negotiate a stream; `on_ready(node_id, props)` once it is live."""
        self._on_ready = on_ready
        self._on_error = on_error
        self._on_token = on_token
        self._on_closed = on_closed
        self._sender = self._conn.get_unique_name()[1:].replace(".", "_")
        self._handle_token = "wr" + secrets.token_hex(8)
        self._session_token = "ws" + secrets.token_hex(8)
        self._get_version()

    def close(self) -> None:
        """Tear the session down (releases the PipeWire node, keeps the token)."""
        if self._closed_sub is not None:
            self._conn.signal_unsubscribe(self._closed_sub)
            self._closed_sub = None
        if self._session:
            self._conn.call(
                PORTAL_NAME,
                self._session,
                SESSION,
                "Close",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                -1,
                None,
                self._close_done,
            )
            self._session = None

    # ---- negotiation steps ----------------------------------------------
    def _get_version(self) -> None:
        self._conn.call(
            PORTAL_NAME,
            PORTAL_PATH,
            "org.freedesktop.DBus.Properties",
            "Get",
            GLib.Variant("(ss)", (SCREENCAST, "version")),
            None,
            Gio.DBusCallFlags.NONE,
            -1,
            None,
            self._version_cb,
        )

    def _version_cb(self, conn, result):
        try:
            value = conn.call_finish(result).unpack()[0]
            self.version = int(value.unpack() if isinstance(value, GLib.Variant) else value)
        except (GLib.Error, ValueError, TypeError):
            self.version = 0
        if self.version and self.version < VERSION_RESTORE_TOKEN:
            log.warning(
                "ScreenCast portal version %s has no restore_token; "
                "screen sharing will be re-confirmed after unlock/suspend",
                self.version,
            )
        self._create()

    def _call(self, method: str, params, callback) -> None:
        def done(conn, result):
            try:
                handle = conn.call_finish(result).unpack()[0]
            except GLib.Error as exc:
                self._fail(f"{method} failed: {exc.message}")
                return
            self._broker.wait(handle, callback)

        self._conn.call(
            PORTAL_NAME,
            PORTAL_PATH,
            SCREENCAST,
            method,
            params,
            None,
            Gio.DBusCallFlags.NONE,
            -1,
            None,
            done,
        )

    def _create(self) -> None:
        options = {
            "handle_token": _variant(self._handle_token),
            "session_handle_token": _variant(self._session_token),
        }
        self._call("CreateSession", GLib.Variant("(a{sv})", (options,)), self._created)

    def _created(self, response, results):
        if response != RESPONSE_SUCCESS:
            self._fail("CreateSession was refused", response)
            return
        session = results.get("session_handle")
        if session is None:
            session = f"{PORTAL_PATH}/session/{self._sender}/{self._session_token}"
        self._session = session.unpack() if isinstance(session, GLib.Variant) else session
        self._select_sources()

    def _select_sources(self) -> None:
        options = {
            "handle_token": _variant("wr" + secrets.token_hex(8)),
            "types": _variant(SOURCE_MONITOR),
            "multiple": _variant(False),
            "cursor_mode": _variant(self._effective_cursor_mode()),
        }
        if self.version >= VERSION_PERSIST:
            options["persist_mode"] = _variant(PERSIST_PERSISTENT)
        if self.version >= VERSION_RESTORE_TOKEN and self._restore_token:
            options["restore_token"] = _variant(self._restore_token)
        self._call(
            "SelectSources",
            GLib.Variant("(oa{sv})", (self._session, options)),
            self._selected,
        )

    def _effective_cursor_mode(self) -> int:
        return self._cursor_mode if self._cursor_mode in (CURSOR_HIDDEN, CURSOR_EMBEDDED) else CURSOR_EMBEDDED

    def _selected(self, response, results):
        if response != RESPONSE_SUCCESS:
            self._fail("no screen was selected", response)
            return
        options = {"handle_token": _variant("wr" + secrets.token_hex(8))}
        self._call("Start", GLib.Variant("(osa{sv})", (self._session, "", options)), self._started)

    def _started(self, response, results):
        if response != RESPONSE_SUCCESS:
            self._fail("Start was refused", response)
            return
        streams = results.get("streams")
        if streams is None:
            self._fail("the portal returned no stream")
            return
        entries = streams.unpack() if isinstance(streams, GLib.Variant) else streams
        if not entries:
            self._fail("the portal returned an empty stream list")
            return
        token = results.get("restore_token")
        if token is not None and self._on_token:
            self._on_token(token.unpack() if isinstance(token, GLib.Variant) else token)
        node_id, props = entries[0][0], entries[0][1]
        props = {k: (v.unpack() if isinstance(v, GLib.Variant) else v) for k, v in (props or {}).items()}
        self._closed_sub = self._conn.signal_subscribe(
            None, SESSION, "Closed", self._session, None, Gio.DBusSignalFlags.NONE, self._closed_cb, None
        )
        log.info("ScreenCast stream ready: node=%s props=%s", node_id, props)
        if self._on_ready:
            self._on_ready(node_id, props)

    def _closed_cb(self, conn, sender, path, iface, member, params, data):
        code, message = params.unpack()
        self._finished = True
        log.warning("ScreenCast session closed by the portal (%s: %s)", code, message)
        if self._on_closed:
            self._on_closed(int(code), str(message))

    def _close_done(self, conn, result):
        try:
            conn.call_finish(result)
        except GLib.Error as exc:
            log.debug("session Close failed: %s", exc.message)

    def _fail(self, message: str, response: int | None = None) -> None:
        if self._finished:
            return
        self._finished = True
        log.warning("ScreenCast negotiation failed: %s", message)
        if self._on_error:
            self._on_error(PortalError(message, response))

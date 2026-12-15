"""Desktop notifications with clickable actions over org.freedesktop.Notifications."""

from __future__ import annotations

import logging

from gi.repository import Gio, GLib

log = logging.getLogger(__name__)

NOTIFY_NAME = "org.freedesktop.Notifications"
NOTIFY_PATH = "/org/freedesktop/Notifications"
NOTIFY_IFACE = "org.freedesktop.Notifications"

ACTION_DEFAULT = "default"
ACTION_OPEN = "open"
ACTION_PAUSE = "pause"
ACTION_RESUME = "resume"


class Notifier:
    """Sends notifications and dispatches their action callbacks.

    `on_action(action)` runs on the GLib main loop with the action key of one
    of *our* notifications (foreign notifications are ignored).
    """

    def __init__(self, conn: Gio.DBusConnection, on_action=None, app_name: str = "Recall"):
        self._conn = conn
        self._on_action = on_action
        self._app_name = app_name
        self._mine: list[int] = []
        self._last_id = 0
        self._sub = conn.signal_subscribe(
            None, NOTIFY_IFACE, "ActionInvoked", NOTIFY_PATH, None,
            Gio.DBusSignalFlags.NONE, self._action_cb, None,
        )

    def notify(
        self,
        summary: str,
        body: str = "",
        actions: list[tuple[str, str]] | None = None,
        timeout_ms: int = 10_000,
        urgency: str = "normal",
        icon: str = "folder-pictures",
    ) -> int:
        if actions is None:
            actions = [(ACTION_DEFAULT, "Open Recall"), (ACTION_OPEN, "Review now")]
        flat: list[str] = []
        for key, label in actions:
            flat += [key, label]
        hints = {
            "urgency": GLib.Variant("s", urgency),
            "desktop-entry": GLib.Variant("s", "wayland-recall"),
        }
        params = GLib.Variant(
            "(susssasa{sv}i)",
            (self._app_name, self._last_id, icon, summary, body, flat, hints, int(timeout_ms)),
        )
        log.info("notification: %s %s", summary, body)

        def done(conn, result):
            try:
                self._last_id = int(conn.call_finish(result).unpack()[0])
            except GLib.Error as exc:
                log.warning("notification failed: %s", exc.message)
                return
            self._mine.append(self._last_id)
            del self._mine[:-8]

        self._conn.call(
            NOTIFY_NAME, NOTIFY_PATH, NOTIFY_IFACE, "Notify", params, None,
            Gio.DBusCallFlags.NONE, -1, None, done,
        )
        return self._last_id

    def _action_cb(self, conn, sender, path, iface, member, params, data):
        notification_id, action = params.unpack()
        if int(notification_id) not in self._mine:
            return
        log.info("notification action: %s", action)
        if self._on_action is not None:
            self._on_action(str(action))

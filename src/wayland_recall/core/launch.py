"""Starting the on-demand review server, and reaching it.

The recorder must open the review UI when a notification is clicked, and the
webserver must know which port it may bind. Both live here, so `recording` never
imports `webserver`; the server itself is started as the console script's
`serve` subcommand, not by importing it.
"""

from __future__ import annotations

import logging
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import Config, read_json

log = logging.getLogger(__name__)


def ping(port: int, timeout: float = 0.6) -> bool:
    """True when a review server answers on `port`."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=timeout) as reply:
            return reply.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def find_free_port(preferred: int) -> int:
    """`preferred` if it binds, otherwise whatever the kernel hands out."""
    for candidate in (preferred, 0):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", candidate))
                return probe.getsockname()[1]
            except OSError:
                continue
    raise RuntimeError("no free port for the review server")


def server_command() -> list[str]:
    """The command that re-runs this package (console script, else module)."""
    executable = Path(sys.executable).parent / "wayland-recall"
    if executable.exists():
        return [str(executable)]
    return [sys.executable, "-m", "wayland_recall"]


def ensure_server(cfg: Config, wait: float = 12.0) -> int:
    """Return the port of a running review server, starting one if needed."""
    port = int(read_json(cfg.server_state_path).get("port") or 0)
    if port and ping(port):
        return port
    cfg.ensure_dirs()
    port = find_free_port(cfg.server_port)
    command = server_command() + ["serve", "--port", str(port)]
    log.info("starting review server: %s", " ".join(command))
    with open(cfg.root / "server.log", "ab") as handle:
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=handle,
            start_new_session=True,
            cwd=str(cfg.root),
        )
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if ping(port, 0.4):
            return port
        time.sleep(0.15)
    raise RuntimeError(f"the review server did not start on port {port} (see server.log)")


def open_url(url: str) -> bool:
    """Open `url` in the user's default browser."""
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio

        Gio.AppInfo.launch_default_for_uri(url, None)
        return True
    except Exception as exc:  # pragma: no cover - depends on the desktop
        log.debug("Gio could not open %s: %s", url, exc)
    try:
        import webbrowser

        return webbrowser.open(url)
    except Exception:
        log.exception("no way to open a browser for %s", url)
        return False


def open_review(cfg: Config, wait: float = 12.0) -> str:
    """Make sure the server runs and open it. Returns the URL."""
    port = ensure_server(cfg, wait)
    url = f"http://127.0.0.1:{port}/"
    open_url(url)
    return url

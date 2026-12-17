"""On-demand local review server (stdlib only, exits when nobody is looking).

Started lazily by the daemon when a notification is clicked, and again whenever
a review is requested. It shuts itself down after `server_idle_seconds` without
a request, so an idle machine runs no web server at all.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ..core import retention
from ..core.config import (
    DAEMON_RESTART,
    SERVER_RESTART,
    Config,
    ConfigError,
    read_json,
    read_state,
    write_json,
)
from ..core.db import Store, connect
from ..core.launch import find_free_port
from . import summarize, ui

log = logging.getLogger(__name__)

DAY = 86_400.0


# --------------------------------------------------------------------------
# server
# --------------------------------------------------------------------------
class ReviewServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, cfg: Config, store: Store):
        super().__init__(address, ReviewHandler)
        self.cfg = cfg
        self.store = store
        self.jobs: dict[str, dict] = {}
        self.jobs_lock = threading.Lock()
        self.last_activity = time.monotonic()
        self.started = time.time()

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    def job_running(self) -> bool:
        return any(job.get("state") == "running" for job in self.jobs.values())

    def idle_seconds(self) -> float:
        return time.monotonic() - self.last_activity


class ReviewHandler(BaseHTTPRequestHandler):
    server_version = "wayland-recall"
    protocol_version = "HTTP/1.1"

    # ---- plumbing --------------------------------------------------------
    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    def _json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _bytes(self, body: bytes, content_type: str, cache: str = "public, max-age=604800") -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, message: str) -> None:
        self._json({"error": message}, status)

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return {}

    def do_GET(self):
        self.server.touch()
        try:
            self._route_get()
        except BrokenPipeError:
            pass
        except Exception as exc:
            log.exception("GET %s failed", self.path)
            self._error(500, str(exc))

    def do_POST(self):
        self.server.touch()
        try:
            self._route_post()
        except BrokenPipeError:
            pass
        except Exception as exc:
            log.exception("POST %s failed", self.path)
            self._error(500, str(exc))

    # ---- routes ----------------------------------------------------------
    def _route_get(self) -> None:
        cfg, store = self.server.cfg, self.server.store
        path, _, query = self.path.partition("?")
        params = {key: values[0] for key, values in urllib.parse.parse_qs(query).items()}

        if path in ("/", "/index.html"):
            return self._bytes(ui.HTML.encode(), "text/html; charset=utf-8", "no-store")
        if path == "/api/ping":
            return self._json({"ok": True, "pid": os.getpid()})
        if path == "/api/status":
            return self._json(self._status())
        if path == "/api/config":
            return self._json(self._config())
        if path == "/api/recall":
            return self._json(self._recall(params))
        if path == "/api/frames":
            return self._json(self._frames(params))
        if path.startswith("/api/job/"):
            job = self.server.jobs.get(path.rsplit("/", 1)[-1])
            if job is None:
                return self._error(404, "no such job")
            return self._json({k: v for k, v in job.items() if k != "log"} | {"log": job.get("log", [])[-40:]})
        if path.startswith("/api/thumb/"):
            return self._image(params, path, thumb=True)
        if path.startswith("/api/frame/"):
            return self._image(params, path, thumb=False)
        if path.startswith("/api/sample/"):
            return self._sample(path)
        return self._error(404, "not found")

    def _route_post(self) -> None:
        path = self.path.partition("?")[0]
        if path == "/api/summarize":
            payload, status = self._start_job(self._body())
            return self._json(payload, status)
        if path == "/api/config":
            payload, status = self._save_config(self._body())
            return self._json(payload, status)
        if path.startswith("/api/summary/"):
            payload, status = self._update_summary(path, self._body())
            return self._json(payload, status)
        if path == "/api/summaries/delete":
            payload, status = self._delete_summaries(self._body())
            return self._json(payload, status)
        if path == "/api/shutdown":
            self._json({"ok": True, "message": "shutting down"})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        return self._error(404, "not found")

    # ---- payloads --------------------------------------------------------
    def _status(self) -> dict:
        cfg, store = self.server.cfg, self.server.store
        stats = store.stats()
        daemon = read_state(cfg)
        alive = False
        if daemon.pid:
            try:
                os.kill(daemon.pid, 0)
                alive = True
            except OSError:
                alive = False
        running = [job for job in self.server.jobs.values() if job.get("state") == "running"]
        return {
            "ok": True,
            "now": time.time(),
            "frames": stats["frames"],
            "bytes": stats["bytes"],
            "summaries": stats["summaries"],
            "first_ts": stats["first_ts"],
            "last_ts": stats["last_ts"],
            "retention_days": cfg.retention_days,
            "capture": {"width": cfg.capture_width, "fps": cfg.fps, "source": cfg.capture_source},
            "daemon": {
                "pid": daemon.pid,
                "alive": alive,
                "state": daemon.state,
                "detail": daemon.detail,
                "last_frame_ts": daemon.last_frame_ts,
                "frames_saved": daemon.frames_saved,
                "has_restore_token": bool(daemon.restore_token),
                "paused_until": daemon.paused_until,
            },
            "vlm": {"base_url": cfg.vlm_base_url, "model": cfg.vlm_model, "api_key": bool(cfg.vlm_api_key)},
            "server": {
                "pid": os.getpid(),
                "port": self.server.server_address[1],
                "uptime": time.time() - self.server.started,
                "idle_seconds": round(self.server.idle_seconds(), 1),
                "idle_timeout": cfg.server_idle_seconds,
            },
            "job": running[0] if running else None,
        }

    def _config(self) -> dict:
        """The settings the config page edits, with their types and help."""
        cfg = self.server.cfg
        return {
            "ok": True,
            "path": str(cfg.config_path),
            "data_dir": str(cfg.root),
            "sections": cfg.schema(),
            "prompt_template": summarize.PROMPT_TEMPLATE,
        }

    def _save_config(self, body: dict) -> tuple[dict, int]:
        """Store a config-page save, then re-read it into the running server."""
        cfg = self.server.cfg
        values = body.get("values", body)
        if not isinstance(values, dict):
            return {"error": "values must be an object"}, 400
        if not values:
            return {"ok": True, "changed": [], "restart": {"daemon": [], "server": []}, "sections": cfg.schema()}, 200
        try:
            changed = cfg.apply(values)
        except ConfigError as exc:
            return {"error": str(exc)}, 400
        cfg.save()
        # Re-read so the VLM and contact-sheet settings apply to later jobs; the
        # bound port, the idle watchdog and the daemon keep what they started with.
        self.server.cfg = Config.load(cfg.config_path)
        restart = {
            "daemon": [name for name in changed if name in DAEMON_RESTART],
            "server": [name for name in changed if name in SERVER_RESTART],
        }
        return {"ok": True, "changed": changed, "restart": restart, "sections": self.server.cfg.schema()}, 200

    def _recall(self, params: dict) -> dict:
        """The recall: legacy [datetime, summary] items plus rich entries."""
        store = self.server.store
        days = float(params.get("days", 7))
        since = time.time() - days * DAY if days > 0 else None
        rows = store.recall(since=since, limit=int(params.get("limit", 500)), offset=int(params.get("offset", 0)))
        samples = store.samples_for([int(row["id"]) for row in rows])
        entries = []
        for row in rows:
            sid = int(row["id"])
            entries.append({
                "id": sid,
                "start_ts": float(row["start_ts"]),
                "end_ts": float(row["end_ts"]),
                "summary": str(row["summary"]),
                "model": str(row["model"]),
                "samples": [
                    {
                        "id": int(sample["id"]),
                        "ts": float(sample["ts"]),
                        "url": f"/api/sample/{int(sample['id'])}",
                    }
                    for sample in samples.get(sid, [])
                ],
            })
        return {
            "items": [[float(row["start_ts"]), str(row["summary"])] for row in rows],
            "entries": entries,
            "total": store.recall_count(),
            "days": days,
        }

    def _frames(self, params: dict) -> dict:
        store = self.server.store
        days = float(params.get("days", 2))
        since = time.time() - days * DAY if days > 0 else None
        rows = store.query_frames(since=since, limit=int(params.get("limit", 600)))
        return {
            "items": [
                {
                    "id": int(row["id"]),
                    "ts": float(row["ts"]),
                    "width": int(row["width"]),
                    "height": int(row["height"]),
                    "bytes": int(row["bytes"]),
                }
                for row in rows
            ],
            "days": days,
        }

    def _sample(self, path: str) -> None:
        store = self.server.store
        try:
            sample_id = int(path.rsplit("/", 1)[-1].split(".")[0])
        except ValueError:
            return self._error(400, "bad sample id")
        row = store.sample(sample_id)
        if row is None:
            return self._error(404, "no such sample")
        source = Path(row["path"] or "")
        if not row["path"] or not source.is_file():
            return self._error(404, "the sample file is gone")
        try:
            body = source.read_bytes()
        except OSError as exc:
            return self._error(404, f"the sample file is unreadable: {exc}")
        return self._bytes(body, "image/webp", "public, max-age=31536000, immutable")

    def _update_summary(self, path: str, body: dict) -> tuple[dict, int]:
        store = self.server.store
        tail = path[len("/api/summary/") :].strip("/")
        try:
            summary_id = int(tail)
        except ValueError:
            return {"error": "bad summary id"}, 400
        text = body.get("summary")
        if not isinstance(text, str) or not text.strip():
            return {"error": "summary must be non-empty text"}, 400
        text = text.strip()
        if not store.update_summary(summary_id, text):
            return {"error": "no such summary"}, 404
        return {"ok": True, "id": summary_id, "summary": text}, 200

    @staticmethod
    def _ts(value) -> float | None:
        if value is None or value == "":
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ValueError("timestamps must be numbers") from None

    def _delete_summaries(self, body: dict) -> tuple[dict, int]:
        store, cfg = self.server.store, self.server.cfg
        rows = []
        if "ids" in body:
            raw_ids = body.get("ids")
            if not isinstance(raw_ids, list):
                return {"error": "ids must be a list"}, 400
            rows = store.summaries_by_ids(raw_ids)
        else:
            try:
                since = self._ts(body.get("since"))
                until = self._ts(body.get("until"))
            except ValueError as exc:
                return {"error": str(exc)}, 400
            if since is None and until is None:
                return {"error": "provide ids or a since/until range"}, 400
            rows = store.summaries_in_range(since, until)
        count = len(rows)
        first = min((float(row["start_ts"]) for row in rows), default=None)
        last = max((float(row["end_ts"]) for row in rows), default=None)
        stats = {"ok": True, "count": count, "first": first, "last": last}
        if body.get("dry_run"):
            return stats | {"dry_run": True}, 200
        if not count:
            return stats | {"deleted": 0}, 200
        deleted = retention.delete_summaries(store, cfg, [int(row["id"]) for row in rows])
        return stats | {"deleted": deleted}, 200

    def _image(self, params: dict, path: str, thumb: bool) -> None:
        cfg, store = self.server.cfg, self.server.store
        try:
            frame_id = int(path.rsplit("/", 1)[-1].split(".")[0])
        except ValueError:
            return self._error(400, "bad frame id")
        row = store.frame(frame_id)
        if row is None:
            return self._error(404, "no such frame")
        # `is_file` (not `exists`) keeps a stale or empty path from turning into a
        # 500: Path('') is the current directory, which PIL refuses to open.
        source = Path(row["path"] or "")
        if not row["path"] or not source.is_file():
            return self._error(404, "the frame file is gone")
        if not thumb:
            try:
                return self._bytes(
                    source.read_bytes(), "image/webp", "public, max-age=31536000, immutable"
                )
            except OSError as exc:
                return self._error(404, f"the frame file is unreadable: {exc}")
        cache = cfg.cache_dir / "thumbs" / f"{frame_id}.webp"
        try:
            fresh = cache.exists() and cache.stat().st_mtime >= source.stat().st_mtime
        except OSError:
            fresh = False
        if not fresh:
            from PIL import Image

            cache.parent.mkdir(parents=True, exist_ok=True)
            with Image.open(source) as image:
                image = image.convert("RGB")
                width = min(360, image.width)
                image = image.resize((width, max(1, round(image.height * width / image.width))))
                image.save(cache, "WEBP", quality=70, method=4)
        return self._bytes(cache.read_bytes(), "image/webp", "public, max-age=86400")

    # ---- summarization jobs ---------------------------------------------
    def _start_job(self, body: dict) -> dict:
        server = self.server
        if server.job_running():
            return {"error": "a summarization job is already running"}, 409
        days = float(body.get("days", 1))
        since = body.get("since")
        if since is None and days > 0:
            since = time.time() - days * DAY
        job = {
            "id": f"{int(time.time() * 1000):x}",
            "state": "running",
            "started": time.time(),
            "finished": 0.0,
            "created": time.time(),
            "progress": {"stage": "start", "done": 0, "total": 0, "message": "preparing"},
            "log": [],
            "results": 0,
            "error": "",
            "days": days,
        }
        with server.jobs_lock:
            server.jobs[job["id"]] = job
            if len(server.jobs) > 8:
                for key in sorted(server.jobs, key=lambda k: server.jobs[k]["created"])[:-8]:
                    server.jobs.pop(key, None)
        threading.Thread(
            target=self._run_job,
            args=(server, job, since, body.get("until"), body.get("limit"), bool(body.get("force"))),
            daemon=True,
        ).start()
        return {"ok": True, "job": job["id"], "since": since}, 200

    @staticmethod
    def _run_job(server, job, since, until, limit, force) -> None:
        def progress(info: dict) -> None:
            job["progress"] = info
            job["log"].append(f"{time.strftime('%H:%M:%S')} {info.get('message', '')}")

        try:
            results = summarize.summarize_new(
                server.store, server.cfg, since=since, until=until, limit=limit,
                force=force, progress=progress,
            )
            job["results"] = len(results)
            job["state"] = "done"
        except Exception as exc:
            log.exception("summarization job failed")
            job["state"] = "error"
            job["error"] = str(exc)
            job["log"].append(f"{time.strftime('%H:%M:%S')} error: {exc}")
        finally:
            job["finished"] = time.time()


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------
def serve(cfg: Config, port: int | None = None, idle_seconds: int | None = None) -> int:
    """Run the review server in the foreground until idle or Ctrl-C."""
    # `systemctl --user stop` must clean up like Ctrl-C does, or server.json goes stale.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    cfg.ensure_dirs()
    idle = int(idle_seconds if idle_seconds is not None else cfg.server_idle_seconds)
    store = Store(connect(cfg.db_path))
    chosen = port or find_free_port(cfg.server_port)
    server = ReviewServer(("127.0.0.1", chosen), cfg, store)
    chosen = server.server_address[1]
    write_json(cfg.server_state_path, {"pid": os.getpid(), "port": chosen, "started": time.time()})
    log.info("review server on http://127.0.0.1:%d/ (idle exit after %ds)", chosen, idle)
    watchdog = threading.Thread(target=_idle_watchdog, args=(server, idle), daemon=True)
    watchdog.start()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if read_json(cfg.server_state_path).get("pid") == os.getpid():
            try:
                cfg.server_state_path.unlink()
            except OSError:
                pass
    log.info("review server stopped")
    return 0


def _idle_watchdog(server: ReviewServer, idle_seconds: int) -> None:
    while True:
        time.sleep(5.0)
        if server.job_running() or server.idle_seconds() < max(30, idle_seconds):
            continue
        log.info("no request for %.0fs, exiting", server.idle_seconds())
        server.shutdown()
        return

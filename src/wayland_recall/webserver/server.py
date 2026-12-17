"""On-demand local review server (Starlette/Uvicorn, exits when nobody is looking).

Started lazily by the daemon when a notification is clicked, and again whenever
a review is requested. It shuts itself down after `server_idle_seconds` without
a request, so an idle machine runs no web server at all.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from functools import partial
from pathlib import Path

import anyio
import uvicorn
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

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
# job state and responses
# --------------------------------------------------------------------------
class JobOwner:
    """Thread-safe summarization job state with an atomic start-if-idle."""

    def __init__(self):
        self._jobs: dict[str, dict] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _snapshot(job: dict, log_limit: int | None = None) -> dict:
        snapshot = dict(job)
        snapshot["progress"] = dict(job.get("progress") or {})
        entries = list(job.get("log") or [])
        if log_limit is not None:
            entries = entries[-log_limit:]
        snapshot["log"] = entries
        return snapshot

    def start_if_idle(self, job: dict) -> bool:
        with self._lock:
            if any(current.get("state") == "running" for current in self._jobs.values()):
                return False
            self._jobs[job["id"]] = job
            if len(self._jobs) > 8:
                for key in sorted(self._jobs, key=lambda k: self._jobs[k]["created"])[:-8]:
                    self._jobs.pop(key, None)
            return True

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return None if job is None else self._snapshot(job, log_limit=40)

    def running(self) -> bool:
        with self._lock:
            return any(job.get("state") == "running" for job in self._jobs.values())

    def running_job(self) -> dict | None:
        with self._lock:
            for job in self._jobs.values():
                if job.get("state") == "running":
                    return self._snapshot(job)
            return None

    def update(self, job_id: str, **fields) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                job.update(fields)

    def append_log(self, job_id: str, message: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                job.setdefault("log", []).append(message)

    def progress(self, job_id: str, info: dict) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job["progress"] = dict(info)
            job.setdefault("log", []).append(
                f"{time.strftime('%H:%M:%S')} {info.get('message', '')}"
            )


def _json(payload: dict, status: int = 200, background: BackgroundTask | None = None) -> JSONResponse:
    return JSONResponse(
        payload,
        status_code=status,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
        },
        background=background,
    )


def _error(status: int, message: str) -> JSONResponse:
    return _json({"error": message}, status)


def _bytes_response(body: bytes, content_type: str, cache: str) -> Response:
    return Response(body, headers={"Content-Type": content_type, "Cache-Control": cache})


class _ActivityMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        request.app.state.last_activity = time.monotonic()
        log.debug(
            "%s %s %s",
            request.client.host if request.client else "-",
            request.method,
            request.url.path,
        )
        return await call_next(request)


async def _handle_http_exception(request: Request, exc: HTTPException) -> Response:
    return _error(exc.status_code, str(exc.detail))


async def _handle_exception(request: Request, exc: Exception) -> Response:
    log.exception("%s %s failed", request.method, request.url.path)
    return _error(500, "internal server error")


# --------------------------------------------------------------------------
# synchronous payload helpers (offloaded from async routes)
# --------------------------------------------------------------------------
def _as_float(value, name: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{name} must be a number") from None


def _as_int(value, name: str) -> int:
    if isinstance(value, bool):
        raise HTTPException(400, f"{name} must be a whole number")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{name} must be a whole number") from None


def _query_float(request: Request, name: str, default: float) -> float:
    raw = request.query_params.get(name)
    return default if raw is None else _as_float(raw, name)


def _query_int(request: Request, name: str, default: int) -> int:
    raw = request.query_params.get(name)
    return default if raw is None else _as_int(raw, name)


async def _json_body(request: Request):
    raw = await request.body()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise HTTPException(400, "invalid JSON") from exc


async def _to_thread(func, *args):
    return await anyio.to_thread.run_sync(partial(func, *args))


def _ts(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError("timestamps must be numbers") from None


def _process_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _status_payload(app: Starlette) -> dict:
    cfg, store = app.state.cfg, app.state.store
    stats = store.stats()
    daemon = read_state(cfg)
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
            "alive": _process_alive(daemon.pid),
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
            "port": app.state.port,
            "uptime": time.time() - app.state.started,
            "idle_seconds": round(time.monotonic() - app.state.last_activity, 1),
            "idle_timeout": cfg.server_idle_seconds,
        },
        "job": app.state.jobs.running_job(),
    }


def _config_payload(cfg: Config) -> dict:
    return {
        "ok": True,
        "path": str(cfg.config_path),
        "data_dir": str(cfg.root),
        "sections": cfg.schema(),
        "prompt_template": summarize.PROMPT_TEMPLATE,
    }


def _save_config_sync(cfg: Config, values: dict) -> tuple[Config, dict]:
    try:
        changed = cfg.apply(values)
    except ConfigError as exc:
        raise HTTPException(400, str(exc)) from exc
    cfg.save()
    fresh = Config.load(cfg.config_path)
    restart = {
        "daemon": [name for name in changed if name in DAEMON_RESTART],
        "server": [name for name in changed if name in SERVER_RESTART],
    }
    return fresh, {"ok": True, "changed": changed, "restart": restart, "sections": fresh.schema()}


def _recall_payload(store: Store, days: float, limit: int, offset: int) -> dict:
    since = time.time() - days * DAY if days > 0 else None
    rows = store.recall(since=since, limit=limit, offset=offset)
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


def _frames_payload(store: Store, days: float, limit: int) -> dict:
    since = time.time() - days * DAY if days > 0 else None
    rows = store.query_frames(since=since, limit=limit)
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


def _sample_payload(store: Store, sample_id: int) -> tuple[bytes, str, str]:
    row = store.sample(sample_id)
    if row is None:
        raise HTTPException(404, "no such sample")
    source = Path(row["path"] or "")
    if not row["path"] or not source.is_file():
        raise HTTPException(404, "the sample file is gone")
    try:
        body = source.read_bytes()
    except OSError as exc:
        raise HTTPException(404, f"the sample file is unreadable: {exc}") from exc
    return body, "image/webp", "public, max-age=31536000, immutable"


def _media_payload(cfg: Config, store: Store, frame_id: int, thumb: bool) -> tuple[bytes, str, str]:
    row = store.frame(frame_id)
    if row is None:
        raise HTTPException(404, "no such frame")
    # `is_file` (not `exists`) keeps a stale or empty path from turning into a
    # 500: Path('') is the current directory, which PIL refuses to open.
    source = Path(row["path"] or "")
    if not row["path"] or not source.is_file():
        raise HTTPException(404, "the frame file is gone")
    if not thumb:
        try:
            return source.read_bytes(), "image/webp", "public, max-age=31536000, immutable"
        except OSError as exc:
            raise HTTPException(404, f"the frame file is unreadable: {exc}") from exc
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
    return cache.read_bytes(), "image/webp", "public, max-age=86400"


def _update_summary_sync(store: Store, summary_id: int, text: str) -> bool:
    return store.update_summary(summary_id, text)


def _delete_summaries_sync(cfg: Config, store: Store, body: dict) -> dict:
    if "ids" in body:
        raw_ids = body.get("ids")
        if not isinstance(raw_ids, list):
            raise HTTPException(400, "ids must be a list")
        rows = store.summaries_by_ids(raw_ids)
    else:
        try:
            since = _ts(body.get("since"))
            until = _ts(body.get("until"))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if since is None and until is None:
            raise HTTPException(400, "provide ids or a since/until range")
        rows = store.summaries_in_range(since, until)
    count = len(rows)
    first = min((float(row["start_ts"]) for row in rows), default=None)
    last = max((float(row["end_ts"]) for row in rows), default=None)
    stats = {"ok": True, "count": count, "first": first, "last": last}
    if body.get("dry_run"):
        return stats | {"dry_run": True}
    if not count:
        return stats | {"deleted": 0}
    deleted = retention.delete_summaries(store, cfg, [int(row["id"]) for row in rows])
    return stats | {"deleted": deleted}


# --------------------------------------------------------------------------
# background work
# --------------------------------------------------------------------------
async def _run_job(
    owner: JobOwner,
    job_id: str,
    state,
    since: float | None,
    until: float | None,
    limit: int | None,
    force: bool,
) -> None:
    def progress(info: dict) -> None:
        owner.progress(job_id, info)

    try:
        results = await anyio.to_thread.run_sync(
            partial(
                summarize.summarize_new,
                state.store,
                state.cfg,
                since=since,
                until=until,
                limit=limit,
                force=force,
                progress=progress,
            ),
            abandon_on_cancel=True,
        )
    except Exception as exc:
        log.exception("summarization job failed")
        owner.update(job_id, state="error", error=str(exc))
        owner.append_log(job_id, f"{time.strftime('%H:%M:%S')} error: {exc}")
    else:
        owner.update(job_id, results=len(results), state="done")
    finally:
        owner.update(job_id, finished=time.time())


def _signal_shutdown(server) -> None:
    if server is not None:
        server.should_exit = True


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------
async def _index(request: Request) -> Response:
    return _bytes_response(ui.HTML.encode(), "text/html; charset=utf-8", "no-store")


async def _ping(request: Request) -> Response:
    return _json({"ok": True, "pid": os.getpid()})


async def _status(request: Request) -> Response:
    return _json(await _to_thread(_status_payload, request.app))


async def _get_config(request: Request) -> Response:
    return _json(_config_payload(request.app.state.cfg))


async def _post_config(request: Request) -> Response:
    body = await _json_body(request)
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be an object")
    values = body.get("values", body)
    if not isinstance(values, dict):
        raise HTTPException(400, "values must be an object")
    cfg = request.app.state.cfg
    if not values:
        return _json({
            "ok": True,
            "changed": [],
            "restart": {"daemon": [], "server": []},
            "sections": cfg.schema(),
        })
    fresh, payload = await _to_thread(_save_config_sync, cfg, values)
    request.app.state.cfg = fresh
    return _json(payload)


async def _recall(request: Request) -> Response:
    days = _query_float(request, "days", 7)
    limit = _query_int(request, "limit", 500)
    offset = _query_int(request, "offset", 0)
    payload = await _to_thread(_recall_payload, request.app.state.store, days, limit, offset)
    return _json(payload)


async def _frames(request: Request) -> Response:
    days = _query_float(request, "days", 2)
    limit = _query_int(request, "limit", 600)
    payload = await _to_thread(_frames_payload, request.app.state.store, days, limit)
    return _json(payload)


async def _job(request: Request) -> Response:
    job = request.app.state.jobs.get(request.path_params["job_id"])
    if job is None:
        raise HTTPException(404, "no such job")
    return _json(job)


async def _sample(request: Request) -> Response:
    body, content_type, cache = await _to_thread(
        _sample_payload, request.app.state.store, request.path_params["sample_id"]
    )
    return _bytes_response(body, content_type, cache)


async def _thumb(request: Request) -> Response:
    body, content_type, cache = await _to_thread(
        _media_payload,
        request.app.state.cfg,
        request.app.state.store,
        request.path_params["frame_id"],
        True,
    )
    return _bytes_response(body, content_type, cache)


async def _frame(request: Request) -> Response:
    body, content_type, cache = await _to_thread(
        _media_payload,
        request.app.state.cfg,
        request.app.state.store,
        request.path_params["frame_id"],
        False,
    )
    return _bytes_response(body, content_type, cache)


async def _post_summarize(request: Request) -> Response:
    state = request.app.state
    body = await _json_body(request)
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be an object")
    days = _as_float(body.get("days", 1), "days")
    raw_since = body.get("since")
    since = _as_float(raw_since, "since") if raw_since is not None else None
    if since is None and days > 0:
        since = time.time() - days * DAY
    raw_until = body.get("until")
    until = _as_float(raw_until, "until") if raw_until is not None else None
    raw_limit = body.get("limit")
    limit = _as_int(raw_limit, "limit") if raw_limit is not None else None
    force = bool(body.get("force"))

    if state.jobs.running():
        return _error(409, "a summarization job is already running")
    now = time.time()
    job = {
        "id": f"{int(now * 1000):x}",
        "state": "running",
        "started": now,
        "finished": 0.0,
        "created": now,
        "progress": {"stage": "start", "done": 0, "total": 0, "message": "preparing"},
        "log": [],
        "results": 0,
        "error": "",
        "days": days,
    }
    if not state.jobs.start_if_idle(job):
        return _error(409, "a summarization job is already running")
    background = BackgroundTask(
        _run_job, state.jobs, job["id"], state, since, until, limit, force
    )
    return _json({"ok": True, "job": job["id"], "since": since}, background=background)


async def _post_summary(request: Request) -> Response:
    body = await _json_body(request)
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be an object")
    summary_id = request.path_params["summary_id"]
    text = body.get("summary")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(400, "summary must be non-empty text")
    text = text.strip()
    updated = await _to_thread(_update_summary_sync, request.app.state.store, summary_id, text)
    if not updated:
        raise HTTPException(404, "no such summary")
    return _json({"ok": True, "id": summary_id, "summary": text})


async def _post_delete_summaries(request: Request) -> Response:
    body = await _json_body(request)
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be an object")
    payload = await _to_thread(
        _delete_summaries_sync, request.app.state.cfg, request.app.state.store, body
    )
    return _json(payload)


async def _post_shutdown(request: Request) -> Response:
    server = getattr(request.app.state, "server", None)
    background = BackgroundTask(_signal_shutdown, server) if server is not None else None
    return _json({"ok": True, "message": "shutting down"}, background=background)


# --------------------------------------------------------------------------
# app and entry point
# --------------------------------------------------------------------------
def create_app(cfg: Config, store: Store) -> Starlette:
    """Build the review application around the configuration and store."""
    app = Starlette(
        routes=[
            Route("/", _index, methods=["GET"]),
            Route("/index.html", _index, methods=["GET"]),
            Route("/api/ping", _ping, methods=["GET"]),
            Route("/api/status", _status, methods=["GET"]),
            Route("/api/config", _get_config, methods=["GET"]),
            Route("/api/config", _post_config, methods=["POST"]),
            Route("/api/recall", _recall, methods=["GET"]),
            Route("/api/frames", _frames, methods=["GET"]),
            Route("/api/job/{job_id}", _job, methods=["GET"]),
            Route("/api/thumb/{frame_id:int}", _thumb, methods=["GET"]),
            Route("/api/frame/{frame_id:int}", _frame, methods=["GET"]),
            Route("/api/sample/{sample_id:int}", _sample, methods=["GET"]),
            Route("/api/summarize", _post_summarize, methods=["POST"]),
            Route("/api/summary/{summary_id:int}", _post_summary, methods=["POST"]),
            Route("/api/summaries/delete", _post_delete_summaries, methods=["POST"]),
            Route("/api/shutdown", _post_shutdown, methods=["POST"]),
        ],
        middleware=[Middleware(_ActivityMiddleware)],
        exception_handlers={HTTPException: _handle_http_exception, Exception: _handle_exception},
    )
    app.state.cfg = cfg
    app.state.store = store
    app.state.jobs = JobOwner()
    app.state.started = time.time()
    app.state.last_activity = time.monotonic()
    app.state.server = None
    app.state.port = 0
    return app


def serve(cfg: Config, port: int | None = None, idle_seconds: int | None = None) -> int:
    """Run the review server in the foreground until idle or Ctrl-C."""
    cfg.ensure_dirs()
    idle = int(idle_seconds if idle_seconds is not None else cfg.server_idle_seconds)
    store = Store(connect(cfg.db_path))
    chosen = port or find_free_port(cfg.server_port)
    app = create_app(cfg, store)
    app.state.port = chosen
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=chosen,
        log_config=None,
        access_log=False,
        timeout_graceful_shutdown=1,
    )
    server = uvicorn.Server(config)
    app.state.server = server
    write_json(cfg.server_state_path, {"pid": os.getpid(), "port": chosen, "started": time.time()})
    log.info("review server on http://127.0.0.1:%d/ (idle exit after %ds)", chosen, idle)
    watchdog = threading.Thread(target=_idle_watchdog, args=(app, server, idle), daemon=True)
    watchdog.start()
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        if read_json(cfg.server_state_path).get("pid") == os.getpid():
            try:
                cfg.server_state_path.unlink()
            except OSError:
                pass
    log.info("review server stopped")
    return 0


def _idle_watchdog(app: Starlette, server: uvicorn.Server, idle_seconds: int) -> None:
    while not server.should_exit:
        time.sleep(5.0)
        idle_for = time.monotonic() - app.state.last_activity
        if app.state.jobs.running() or idle_for < max(30, idle_seconds):
            continue
        log.info("no request for %.0fs, exiting", idle_for)
        server.should_exit = True
        return

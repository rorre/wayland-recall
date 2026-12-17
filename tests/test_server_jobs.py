from __future__ import annotations

import json
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import uvicorn
from PIL import Image

from wayland_recall.core.config import Config
from wayland_recall.core.db import Store, connect
from wayland_recall.core.launch import find_free_port
from wayland_recall.webserver import server as server_module
from wayland_recall.webserver.server import create_app, serve


def _json_request(url: str, payload: dict | None = None, timeout: float = 5.0) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def _wait_for(predicate, timeout: float = 5.0, label: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {label}")


def _wait_json(url: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return _json_request(url)
        except OSError:
            time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {url}")


def test_background_job_returns_before_completion(tmp_path):
    release = threading.Event()
    seen: list[dict] = []

    class FakeVLMHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            seen.append(json.loads(self.rfile.read(length) or b"{}"))
            release.wait(timeout=5.0)
            reply = {
                "id": "1",
                "object": "chat.completion",
                "created": 0,
                "model": "fake",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": json.dumps({"summary": "fake summary", "evidence": [[0, 0]]}),
                    },
                    "finish_reason": "stop",
                }],
            }
            body = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass

    fake_vlm = ThreadingHTTPServer(("127.0.0.1", 0), FakeVLMHandler)
    threading.Thread(target=fake_vlm.serve_forever, daemon=True).start()

    cfg = Config(data_dir=str(tmp_path))
    cfg.ensure_dirs()
    cfg.vlm_base_url = f"http://127.0.0.1:{fake_vlm.server_address[1]}/v1"
    cfg.vlm_model = "fake"
    cfg.vlm_timeout_seconds = 10
    cfg.vlm_max_tokens = 512
    cfg.sheet_columns = 1
    cfg.sheet_tile_width = 64
    cfg.summary_max_frames = 1
    cfg.samples_per_summary = 1
    cfg.history_count = 0
    store = Store(connect(cfg.db_path))
    try:
        frame_path = cfg.frames_dir / "frame.webp"
        Image.new("RGB", (64, 36), (20, 30, 40)).save(frame_path, "WEBP")
        store.add_frame(
            ts=time.time(),
            path=str(frame_path),
            phash="0" * 64,
            width=64,
            height=36,
            size=frame_path.stat().st_size,
        )
        app = create_app(cfg, store)
        server = uvicorn.Server(uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            log_config=None,
            access_log=False,
        ))
        app.state.server = server
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            _wait_for(lambda: server.started, label="uvicorn startup")
            port = server.servers[0].sockets[0].getsockname()[1]
            app.state.port = port
            base = f"http://127.0.0.1:{port}"

            started = _json_request(f"{base}/api/summarize", {"days": 1}, timeout=2.0)
            assert started["ok"] is True
            job_id = started["job"]

            running = _json_request(f"{base}/api/job/{job_id}")
            assert running["state"] == "running"

            release.set()
            job = running
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                job = _json_request(f"{base}/api/job/{job_id}")
                if job["state"] != "running":
                    break
                time.sleep(0.05)

            assert job["state"] == "done"
            assert job["results"] == 1
            assert seen and seen[0]["model"] == "fake"
            assert store.recall_count() == 1
        finally:
            release.set()
            server.should_exit = True
            thread.join(timeout=5.0)
    finally:
        fake_vlm.shutdown()
        fake_vlm.server_close()
        store.conn.close()


def test_serve_cleans_state_on_shutdown_route(tmp_path):
    cfg = Config(data_dir=str(tmp_path))
    port = find_free_port(0)
    thread = threading.Thread(target=serve, args=(cfg, port, 30), daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        assert _wait_json(f"{base}/api/ping")["ok"] is True
        assert cfg.server_state_path.exists()

        response = _json_request(f"{base}/api/shutdown", {})
        assert response == {"ok": True, "message": "shutting down"}
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert not cfg.server_state_path.exists()
    finally:
        if thread.is_alive():
            try:
                _json_request(f"http://127.0.0.1:{port}/api/shutdown", {})
            except OSError:
                pass
            thread.join(timeout=5.0)


def test_shutdown_aborts_running_job_promptly(tmp_path, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def slow_summarize(store, cfg, **kwargs):
        entered.set()
        release.wait(timeout=5.0)
        finished.set()
        return []

    monkeypatch.setattr(server_module.summarize, "summarize_new", slow_summarize)
    cfg = Config(data_dir=str(tmp_path))
    port = find_free_port(0)
    thread = threading.Thread(target=serve, args=(cfg, port, 30), daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        assert _wait_json(f"{base}/api/ping")["ok"] is True
        started = _json_request(f"{base}/api/summarize", {"days": 1})
        assert started["ok"] is True
        assert entered.wait(timeout=5.0)

        response = _json_request(f"{base}/api/shutdown", {})
        assert response == {"ok": True, "message": "shutting down"}
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert not cfg.server_state_path.exists()
    finally:
        release.set()
        finished.wait(timeout=5.0)
        if thread.is_alive():
            thread.join(timeout=5.0)

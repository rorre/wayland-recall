from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from PIL import Image
from starlette.testclient import TestClient

from wayland_recall.core.config import Config
from wayland_recall.core.db import Store, connect
from wayland_recall.webserver.server import JobOwner, create_app


@pytest.fixture
def review(tmp_path):
    cfg = Config(data_dir=str(tmp_path))
    cfg.ensure_dirs()
    store = Store(connect(cfg.db_path))
    app = create_app(cfg, store)
    try:
        yield cfg, store, app
    finally:
        store.conn.close()


def test_index_ping_and_no_store_headers(review):
    cfg, store, app = review
    with TestClient(app) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert "Recall" in index.text
        assert index.headers["cache-control"] == "no-store"

        ping = client.get("/api/ping")
        assert ping.status_code == 200
        assert ping.json()["ok"] is True
        assert ping.headers["cache-control"] == "no-store"


def test_typed_path_ids_and_method_errors_are_json(review):
    cfg, store, app = review
    with TestClient(app) as client:
        bad_id = client.get("/api/frame/not-an-int")
        assert bad_id.status_code == 404
        assert "error" in bad_id.json()

        bad_method = client.post("/api/ping")
        assert bad_method.status_code == 405
        assert "error" in bad_method.json()


def test_malformed_json_and_query_values_return_400(review):
    cfg, store, app = review
    with TestClient(app) as client:
        malformed = client.post(
            "/api/config", content=b"{bad", headers={"content-type": "application/json"}
        )
        assert malformed.status_code == 400
        assert malformed.json() == {"error": "invalid JSON"}

        bad_query = client.get("/api/frames?days=nope")
        assert bad_query.status_code == 400
        assert bad_query.json() == {"error": "days must be a number"}


def test_unhandled_error_returns_generic_500(review, monkeypatch):
    cfg, store, app = review

    def boom():
        raise RuntimeError("secret internals")

    monkeypatch.setattr(store, "stats", boom)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/api/status")
        assert response.status_code == 500
        assert response.json() == {"error": "internal server error"}


def test_config_save_updates_running_app_and_restart_scope(review):
    cfg, store, app = review
    with TestClient(app) as client:
        saved = client.post("/api/config", json={"values": {"server_idle_seconds": 60}})
        assert saved.status_code == 200
        payload = saved.json()
        assert payload["changed"] == ["server_idle_seconds"]
        assert payload["restart"] == {"daemon": [], "server": ["server_idle_seconds"]}
        assert app.state.cfg.server_idle_seconds == 60
        assert Config.load(cfg.config_path).server_idle_seconds == 60

        rejected = client.post("/api/config", json={"values": {"server_idle_seconds": 1}})
        assert rejected.status_code == 400
        assert "between" in rejected.json()["error"]


def test_frame_and_thumbnail_media_serving(review):
    cfg, store, app = review
    path = cfg.frames_dir / "frame.webp"
    Image.new("RGB", (640, 360), (20, 30, 40)).save(path, "WEBP")
    frame_id = store.add_frame(
        ts=time.time(),
        path=str(path),
        phash="0" * 64,
        width=640,
        height=360,
        size=path.stat().st_size,
    )
    with TestClient(app) as client:
        full = client.get(f"/api/frame/{frame_id}")
        assert full.status_code == 200
        assert full.headers["content-type"] == "image/webp"
        assert full.headers["cache-control"] == "public, max-age=31536000, immutable"

        thumb = client.get(f"/api/thumb/{frame_id}")
        assert thumb.status_code == 200
        assert thumb.headers["content-type"] == "image/webp"
        assert thumb.headers["cache-control"] == "public, max-age=86400"
        assert (cfg.cache_dir / "thumbs" / f"{frame_id}.webp").exists()


def test_job_owner_start_if_idle_is_atomic():
    owner = JobOwner()
    barrier = threading.Barrier(2)

    def start(index: int) -> bool:
        barrier.wait(timeout=5)
        return owner.start_if_idle({
            "id": str(index),
            "state": "running",
            "created": float(index),
            "started": time.time(),
            "finished": 0.0,
            "progress": {},
            "log": [],
        })

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, (1, 2)))

    assert results.count(True) == 1
    assert owner.running()

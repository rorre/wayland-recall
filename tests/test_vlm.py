from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from openai import OpenAIError
from PIL import Image

from wayland_recall.core.config import Config
from wayland_recall.core.db import Store, connect
from wayland_recall.webserver import summarize
from wayland_recall.webserver.summarize import Frame, Sheet, VLMClient, VLMError, summarize_new


def _reply(content, finish_reason: str = "stop"):
    return SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=content),
        finish_reason=finish_reason,
    )])


class _FakeCompletions:
    def __init__(self, results):
        self.results = list(results)
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class _FakeSDK:
    def __init__(self, results):
        self.completions = _FakeCompletions(results)
        self.chat = SimpleNamespace(completions=self.completions)


def _sheet_and_frame(tmp_path):
    sheet_path = tmp_path / "sheet.jpg"
    sheet_path.write_bytes(b"fake-jpeg")
    frame = Frame(id=3, ts=10.0, path=str(tmp_path / "frame.webp"))
    sheet = Sheet(path=sheet_path, frames=[frame], start_ts=0.0, end_ts=10.0)
    return sheet, frame


def test_payload_and_retry_without_reasoning(tmp_path):
    sheet, frame = _sheet_and_frame(tmp_path)
    sdk = _FakeSDK([
        _reply(""),
        _reply(json.dumps({"summary": "did work", "evidence": [[0, 0]]})),
    ])
    client = VLMClient("http://example.test/v1", "model-x", client=sdk, max_tokens=128)

    summary, evidence = client.describe_block([sheet], "history text", [frame], tiles=1, max_samples=1)

    assert summary == "did work"
    assert evidence == [frame]
    assert len(sdk.completions.calls) == 2
    first, second = sdk.completions.calls
    assert "extra_body" not in first
    assert second["extra_body"] == {"reasoning": {"enabled": False}}
    assert first["model"] == "model-x"
    assert first["temperature"] == 0.1
    assert first["max_tokens"] == 128
    content = first["messages"][0]["content"]
    assert content[0]["type"] == "text"
    assert any(item.get("type") == "image_url" for item in content)
    assert any(item.get("text") == "history text" for item in content)


def test_content_parts_are_flattened(tmp_path):
    sheet, frame = _sheet_and_frame(tmp_path)
    payload = json.dumps({"summary": "parts summary", "evidence": []})
    sdk = _FakeSDK([
        _reply([{"type": "text", "text": payload[:10]}, {"type": "text", "text": payload[10:]}]),
    ])
    client = VLMClient("http://example.test/v1", "model-x", client=sdk)

    summary, evidence = client.describe_block([sheet], "", [frame], tiles=1, max_samples=1)

    assert summary == "parts summary"
    assert evidence == [frame]


def test_length_finish_reason_keeps_vlm_error(tmp_path):
    sheet, frame = _sheet_and_frame(tmp_path)
    sdk = _FakeSDK([_reply(None, "length"), _reply(None, "length")])
    client = VLMClient("http://example.test/v1", "model-x", client=sdk)

    with pytest.raises(VLMError, match="vlm_max_tokens"):
        client.describe_block([sheet], "", [frame], tiles=1, max_samples=1)


def test_sdk_errors_map_to_vlm_error(tmp_path):
    sheet, frame = _sheet_and_frame(tmp_path)
    sdk = _FakeSDK([OpenAIError("offline"), OpenAIError("offline")])
    client = VLMClient("http://example.test/v1", "model-x", client=sdk)

    with pytest.raises(VLMError, match="offline"):
        client.describe_block([sheet], "", [frame], tiles=1, max_samples=1)
    assert len(sdk.completions.calls) == 2


def test_internal_sdk_client_uses_placeholder_and_no_retries(tmp_path, monkeypatch):
    sheet, frame = _sheet_and_frame(tmp_path)
    created: dict = {}
    sdk = _FakeSDK([_reply(json.dumps({"summary": "ok", "evidence": []}))])

    class FakeOpenAI:
        def __init__(self, **kwargs):
            created.update(kwargs)
            self.chat = sdk.chat

        def close(self):
            created["closed"] = True

    monkeypatch.setattr(summarize, "OpenAI", FakeOpenAI)
    client = VLMClient("http://example.test/v1/", "model-x", api_key="", timeout=9, max_tokens=100)
    try:
        summary, _ = client.describe_block([sheet], "", [frame], tiles=1, max_samples=1)
    finally:
        client.close()

    assert summary == "ok"
    assert created["base_url"] == "http://example.test/v1"
    assert created["api_key"] == "not-needed"
    assert created["timeout"] == 9
    assert created["max_retries"] == 0
    assert created["closed"] is True


def test_summarize_new_uses_injected_client_without_closing(tmp_path):
    cfg = Config(data_dir=str(tmp_path))
    cfg.ensure_dirs()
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
            ts=0.0,
            path=str(frame_path),
            phash="0" * 64,
            width=64,
            height=36,
            size=frame_path.stat().st_size,
        )

        class FakeVLM:
            model = "injected"
            closed = False

            def describe_block(self, sheets, history, sampled, tiles, max_samples):
                return "injected summary", sampled[:1]

            def close(self):
                self.closed = True

        fake = FakeVLM()
        results = summarize_new(store, cfg, client=fake)

        assert results == [(0.0, "injected summary")]
        assert fake.closed is False
        assert store.recall_count() == 1
    finally:
        store.conn.close()

"""Contact sheets and batch summarization through an OpenAI-compatible VLM.

Sabotaging the "recall" structure: every summary is stored as
(start_ts, concise description of the action), see `db.Store.add_summary`.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger(__name__)

PROMPT = """You are reviewing automatic screenshots of a Linux desktop.
Each image is a contact sheet: a grid of screenshots of the same screen taken \
in chronological order (left to right, then top to bottom) at 1 frame per second \
whenever the picture changed. Every tile is labelled with its capture time \
(HH:MM:SS) and the sheet header shows its date and time span.

For each contact sheet, say in at most 12 words what the person was doing.
Describe activity, not the desktop chrome: name the application, the document or \
site and the task ("writing Python tests in Konsole", "reading release notes in \
Firefox"). Never mention that these are screenshots.

Answer with STRICT JSON only, no prose and no code fences:
[{"index": 0, "summary": "..."}, {"index": 1, "summary": "..."}]

The sheets are numbered in the order given, starting at 0."""


class VLMError(Exception):
    pass


@dataclass
class Frame:
    id: int
    ts: float
    path: str


@dataclass
class Sheet:
    path: Path
    frames: list[Frame]
    start_ts: float
    end_ts: float

    @property
    def frame_ids(self) -> list[int]:
        return [f.id for f in self.frames]

    def label(self) -> str:
        return f"{stamp(self.start_ts)} to {stamp(self.end_ts, '%H:%M:%S')}"


def stamp(ts: float, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    return datetime.fromtimestamp(ts).strftime(fmt)


def chunk(items: list, size: int) -> list[list]:
    size = max(1, int(size))
    return [items[i : i + size] for i in range(0, len(items), size)]


def group_frames(frames: list[Frame], gap_seconds: float) -> list[list[Frame]]:
    """Split frames wherever the recording paused for longer than `gap_seconds`."""
    groups: list[list[Frame]] = []
    current: list[Frame] = []
    previous: float | None = None
    for frame in frames:
        if previous is not None and frame.ts - previous > gap_seconds and current:
            groups.append(current)
            current = []
        current.append(frame)
        previous = frame.ts
    if current:
        groups.append(current)
    return groups


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover - Pillow < 10.1
        return ImageFont.load_default()


def build_sheet(frames: list[Frame], out_path: Path, cfg) -> Sheet | None:
    """Draw one timestamped contact sheet. Returns None if no frame is readable."""
    cols = max(1, int(cfg.sheet_columns))
    rows = math.ceil(len(frames) / cols)
    tile_w = int(cfg.sheet_tile_width)
    with Image.open(frames[0].path) as probe:
        src_w, src_h = probe.size
    tile_h = max(1, round(tile_w * src_h / src_w))
    pad, bar, head = 8, 20, 28
    width = pad + cols * (tile_w + pad)
    height = head + pad + rows * (tile_h + bar + pad)
    sheet = Image.new("RGB", (width, height), (16, 16, 18))
    draw = ImageDraw.Draw(sheet)
    small, large = _font(13), _font(15)
    draw.text((pad, 7), f"{stamp(frames[0].ts)}  |  {len(frames)} frames", fill=(235, 235, 240), font=large)
    pasted = 0
    for index, frame in enumerate(frames):
        row, col = divmod(index, cols)
        x = pad + col * (tile_w + pad)
        y = head + pad + row * (tile_h + bar + pad)
        try:
            with Image.open(frame.path) as image:
                sheet.paste(image.convert("RGB").resize((tile_w, tile_h)), (x, y))
            pasted += 1
        except (OSError, ValueError) as exc:
            log.warning("cannot use frame %s in a sheet: %s", frame.path, exc)
        draw.text((x + 4, y + tile_h + 3), stamp(frame.ts, "%H:%M:%S"), fill=(205, 205, 215), font=small)
    if not pasted:
        return None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, "JPEG", quality=int(cfg.sheet_jpeg_quality), optimize=True)
    return Sheet(out_path, list(frames), frames[0].ts, frames[-1].ts)


def sheet_path_for(frames: list[Frame], cfg) -> Path:
    start = datetime.fromtimestamp(frames[0].ts)
    name = f"{start.strftime('%Y%m%d-%H%M%S')}_{len(frames):02d}f.jpg"
    return cfg.sheets_dir / start.strftime("%Y/%m") / name


def data_uri(path: Path) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def extract_json_array(text: str) -> list:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```")[1] if len(text.split("```")) > 1 else text
        text = text.removeprefix("json").strip()
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end == -1 or end < start:
        raise VLMError("the model did not answer with a JSON array")
    try:
        payload = json.loads(text[start : end + 1])
    except ValueError as exc:
        raise VLMError(f"unparsable model answer: {exc}") from exc
    if not isinstance(payload, list):
        raise VLMError("the model answer was not a list")
    return payload


class VLMClient:
    """Minimal OpenAI-compatible chat client (Ollama, llama.cpp, OpenRouter, ...)."""

    def __init__(self, base_url: str, model: str, api_key: str = "", timeout: int = 180,
                 max_tokens: int = 8192):
        self.base_url = (base_url or "").rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        # Output budget for one request. A reasoning model spends it on its trace
        # before the JSON, so it must be well above the (short) answer itself.
        self.max_tokens = max(64, int(max_tokens))

    @property
    def endpoint(self) -> str:
        if not self.base_url:
            raise VLMError("no VLM endpoint configured (vlm_base_url)")
        return f"{self.base_url}/chat/completions"

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _post(self, payload: dict) -> dict:
        request = urllib.request.Request(
            self.endpoint, data=json.dumps(payload).encode(), headers=self._headers()
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:400].decode("utf-8", "replace")
            raise VLMError(f"{self.endpoint} answered HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise VLMError(f"cannot reach {self.endpoint}: {exc}") from exc
        try:
            return json.loads(body)
        except ValueError as exc:
            raise VLMError(f"{self.endpoint} answered with invalid JSON") from exc

    @staticmethod
    def _choice(reply: dict) -> tuple[dict, str]:
        """The first choice's message and its finish_reason."""
        try:
            choice = reply["choices"][0]
            message = choice["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise VLMError(f"unexpected answer shape: {str(reply)[:200]}") from exc
        if not isinstance(message, dict):
            raise VLMError(f"unexpected answer shape: {str(reply)[:200]}")
        return message, str(choice.get("finish_reason") or "")

    @staticmethod
    def _content(message: dict, finish: str = "") -> str:
        content = message.get("content")
        if isinstance(content, list):  # some providers answer with content parts
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        text = "" if content is None else str(content)
        if text.strip():
            return text
        if finish == "length":
            raise VLMError(
                "the model used its whole vlm_max_tokens budget without answering"
                " (finish_reason: length) — raise it, or pick a model that does not reason"
                " first"
            )
        raise VLMError(f"the model sent no text (finish_reason: {finish or 'none'}): {str(message)[:200]}")

    def describe_sheets(self, sheets: list[Sheet]) -> list[str]:
        """Summarize sheets, degrading: the batch, the batch without the model's
        reasoning trace, then one sheet at a time (a failed sheet gives "")."""
        try:
            return self._describe_batch(sheets)
        except VLMError as exc:
            log.warning("batched summary failed (%s); retrying without reasoning", exc)
        try:
            return self._describe_batch(sheets, reasoning=False)
        except VLMError as exc:
            if len(sheets) == 1:
                raise
            log.warning("summary without reasoning failed (%s); retrying sheets individually", exc)
        texts = []
        for sheet in sheets:
            try:
                texts.append(self._describe_batch([sheet], reasoning=False)[0])
            except VLMError as exc:
                log.warning("sheet %s failed (%s)", sheet.label(), exc)
                texts.append("")
        return texts

    def _describe_batch(self, sheets: list[Sheet], reasoning: bool = True) -> list[str]:
        content: list[dict] = [{"type": "text", "text": PROMPT}]
        for index, sheet in enumerate(sheets):
            content.append({"type": "text", "text": f"Sheet {index}: {sheet.label()}"})
            content.append({"type": "image_url", "image_url": {"url": data_uri(sheet.path)}})
        payload = {
            "model": self.model,
            "temperature": 0.1,
            "max_tokens": self.max_tokens,
            "messages": [{"role": "user", "content": content}],
        }
        if not reasoning:
            # OpenRouter-style switch: answer directly instead of spending the
            # budget on a chain of thought first. Models that do not reason ignore it.
            payload["reasoning"] = {"enabled": False}
        reply = self._post(payload)
        message, finish = self._choice(reply)
        return self._parse_array(self._content(message, finish), len(sheets))

    def _parse_array(self, text: str, expected: int) -> list[str]:
        payload = extract_json_array(text)
        by_index = {}
        for item in payload:
            if not isinstance(item, dict):
                continue
            index = item.get("index")
            summary = str(item.get("summary", "")).strip()
            if isinstance(index, int) and summary:
                by_index[index] = summary
        if len(by_index) != expected:
            raise VLMError(
                f"the model answered {len(by_index)} of {expected} sheets: {text[:200]}"
            )
        return [by_index[i] for i in range(expected)]


def summarize_new(
    store,
    cfg,
    since: float | None = None,
    until: float | None = None,
    limit: int | None = None,
    force: bool = False,
    progress=None,
) -> list[tuple[float, str]]:
    """Summarize frames no summary covers yet. Returns [(datetime, summary)].

    `progress(dict)` is called with {stage, done, total, message}.
    """
    rows = (
        store.query_frames(since, until, limit or 4000, order="ASC")
        if force
        else store.uncovered_frames(since, until, limit or 4000)
    )
    if not rows:
        if progress:
            progress({"stage": "done", "done": 0, "total": 0, "message": "nothing new to summarize"})
        return []

    frames = [Frame(int(r["id"]), float(r["ts"]), str(r["path"])) for r in rows]
    tiles = max(1, int(cfg.sheet_columns)) ** 2
    sheets: list[list[Frame]] = []
    for group in group_frames(frames, cfg.sheet_gap_seconds):
        sheets.extend(chunk(group, tiles))

    client = VLMClient(
        cfg.vlm_base_url, cfg.vlm_model, cfg.vlm_api_key, cfg.vlm_timeout_seconds, cfg.vlm_max_tokens
    )
    results: list[tuple[float, str]] = []
    batches = chunk(sheets, max(1, int(cfg.vlm_batch)))
    total = len(sheets)
    done = failed = 0
    last_error = ""
    if progress:
        progress({"stage": "sheets", "done": 0, "total": total, "message": f"{len(frames)} frames, {total} sheets"})
    for index, batch in enumerate(batches, start=1):
        built = [s for s in (build_sheet(f, sheet_path_for(f, cfg), cfg) for f in batch) if s]
        if not built:
            done += len(batch)
            continue
        if progress:
            progress(
                {
                    "stage": "vlm",
                    "done": done,
                    "total": total,
                    "message": (
                        f"batch {index}/{len(batches)}: sheets {done + 1}-{done + len(built)}"
                        f" of {total} -> {client.model}"
                    ),
                }
            )
        try:
            texts = client.describe_sheets(built)
        except VLMError as exc:
            # One stubborn sheet must not throw away the rest of the recall.
            log.warning("batch %d/%d failed: %s", index, len(batches), exc)
            texts, last_error = [""] * len(built), str(exc)
        for sheet, text in zip(built, texts):
            if not text:
                failed += 1
                continue
            store.add_summary(
                sheet.start_ts, sheet.end_ts, text, client.model, str(sheet.path), sheet.frame_ids
            )
            results.append((sheet.start_ts, text))
            log.info("summary %s: %s", stamp(sheet.start_ts), text)
        done += len(built)
        if progress:
            progress(
                {
                    "stage": "vlm",
                    "done": done,
                    "total": total,
                    "message": f"{len(results)} summaries stored" + (f", {failed} sheets failed" if failed else ""),
                }
            )
    if failed and not results:
        raise VLMError(f"no sheet could be summarized; last error: {last_error}")
    if progress:
        progress(
            {
                "stage": "done",
                "done": total,
                "total": total,
                "message": f"{len(results)} summaries over {len(frames)} frames"
                + (f", {failed} sheets failed" if failed else ""),
            }
        )
    return results



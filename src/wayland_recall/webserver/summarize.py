"""Contact sheets and block summarization through an OpenAI-compatible VLM.

The recall structure is a list of (start_ts, concise description) pairs, see
`db.Store.add_summary`. Each summary covers one activity block: uncovered frames
grouped by recording gaps, split at 15 minutes, sampled uniformly and rendered
into one or more timestamped contact sheets.
"""

from __future__ import annotations

import base64
import bisect
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from openai import OpenAI, OpenAIError
from PIL import Image, ImageDraw, ImageFont

from ..core import retention

log = logging.getLogger(__name__)

MAX_BLOCK_SECONDS = 15 * 60

PROMPT_TEMPLATE = """You are reviewing automatic screenshots of a Linux desktop.
Each image is a contact sheet: a grid of screenshots of the same screen taken in \
chronological order (left to right, then top to bottom) whenever the picture \
changed. Every tile is labelled with its capture time (HH:MM:SS) and the sheet \
header shows its date and time span. One request contains all sheets of one \
activity block; the timestamps show how activity unfolded and when the person \
was inactive or paused.

Previous activity summaries, when present, are context only: they describe what \
happened before this block. Do not repeat them.

For this block, say in at most 16 words what the person was doing. Describe \
activity, not the desktop chrome: name the application, the document or site and \
the task ("writing Python tests in Konsole", "reading release notes in Firefox").
- If a virtual machine window is in the foreground, describe what is happening \
inside the guest VM; ignore the host window chrome.
- If a terminal is in the foreground, state the purpose of what the terminal is \
doing at a high level: the task, program or workflow being worked on. Never \
transcribe literal commands or output.
- If a terminal runs inside a VM, the VM rule wins.
Never mention that these are screenshots.

Answer with STRICT JSON only, no prose and no code fences:
{"summary": "...", "evidence": [[0, 0], [1, 4]]}

`evidence` lists up to __MAX_SAMPLES__ [sheet_index, tile_index] pair(s) \
identifying the tiles that best justify the summary. Sheet and tile indices start \
at 0; tiles are numbered left to right, then top to bottom. Use fewer pairs if \
fewer tiles are relevant."""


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


@dataclass
class Block:
    frames: list[Frame]
    start_ts: float
    end_ts: float

    @property
    def frame_ids(self) -> list[int]:
        return [f.id for f in self.frames]

    def label(self) -> str:
        return f"{stamp(self.start_ts)} to {stamp(self.end_ts, '%H:%M:%S')}"


def prompt_for(max_samples: int) -> str:
    return PROMPT_TEMPLATE.replace("__MAX_SAMPLES__", str(max(1, int(max_samples))))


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


def blocks_for_frames(
    frames: list[Frame],
    gap_seconds: float,
    max_block_seconds: float = MAX_BLOCK_SECONDS,
) -> list[Block]:
    """Existing gap grouping, then split any block longer than `max_block_seconds`."""
    blocks: list[Block] = []
    for group in group_frames(frames, gap_seconds):
        current: list[Frame] = []
        for frame in group:
            if (
                current
                and max_block_seconds
                and frame.ts - current[0].ts > max_block_seconds
            ):
                blocks.append(Block(current, current[0].ts, current[-1].ts))
                current = []
            current.append(frame)
        if current:
            blocks.append(Block(current, current[0].ts, current[-1].ts))
    return blocks


def sample_frames(frames: list[Frame], limit: int) -> list[Frame]:
    """Pick up to `limit` frames uniformly over the time span, first and last kept."""
    limit = max(1, int(limit))
    if len(frames) <= limit:
        return list(frames)
    if limit == 1:
        return [frames[0]]
    times = [frame.ts for frame in frames]
    t0, t1 = times[0], times[-1]
    chosen: set[int] = set()
    for i in range(limit):
        target = t0 + (t1 - t0) * i / (limit - 1)
        pos = bisect.bisect_left(times, target)
        candidates = [j for j in (pos - 1, pos) if 0 <= j < len(frames)]
        best = None
        best_dist = None
        for j in candidates:
            if j in chosen:
                continue
            dist = abs(times[j] - target)
            if best_dist is None or dist < best_dist:
                best, best_dist = j, dist
        if best is not None:
            chosen.add(best)
    if len(chosen) < limit:
        for i in range(limit):
            if len(chosen) >= limit:
                break
            chosen.add(round(i * (len(frames) - 1) / (limit - 1)))
    if len(chosen) < limit:
        for i in range(len(frames)):
            if len(chosen) >= limit:
                break
            chosen.add(i)
    return [frames[i] for i in sorted(chosen)]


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


def extract_json_object(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        parts = text.split("```")
        text = parts[1] if len(parts) > 1 else text
        text = text.removeprefix("json").strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise VLMError("the model did not answer with a JSON object")
    try:
        payload = json.loads(text[start : end + 1])
    except ValueError as exc:
        raise VLMError(f"unparsable model answer: {exc}") from exc
    if not isinstance(payload, dict):
        raise VLMError("the model answer was not an object")
    return payload


def _evidence_indices(raw, total: int, tiles: int, max_samples: int) -> list[int]:
    if not isinstance(raw, list):
        return []
    picked: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if len(picked) >= max_samples:
            break
        if isinstance(item, dict):
            sheet, tile = item.get("sheet"), item.get("tile")
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            sheet, tile = item[0], item[1]
        else:
            continue
        if isinstance(sheet, bool) or isinstance(tile, bool):
            continue
        if not isinstance(sheet, int) or not isinstance(tile, int):
            continue
        if sheet < 0 or tile < 0:
            continue
        index = sheet * tiles + tile
        if index >= total or index in seen:
            continue
        seen.add(index)
        picked.append(index)
    return picked


def _save_samples(frames: list[Frame], cfg) -> list[tuple[str, int, float]]:
    if not frames:
        return []
    base = cfg.samples_dir / datetime.fromtimestamp(frames[0].ts).strftime("%Y/%m")
    base.mkdir(parents=True, exist_ok=True)
    saved: list[tuple[str, int, float]] = []
    for pos, frame in enumerate(frames):
        name = f"{datetime.fromtimestamp(frame.ts).strftime('%Y%m%d-%H%M%S')}_{frame.id}_{pos}.webp"
        out = base / name
        try:
            with Image.open(frame.path) as image:
                image.convert("RGB").save(out, "WEBP", quality=80, method=2)
            saved.append((str(out), frame.id, frame.ts))
        except (OSError, ValueError) as exc:
            log.warning("cannot save sample for frame %s: %s", frame.path, exc)
            try:
                out.unlink()
            except OSError:
                pass
    return saved


def history_text(rows) -> str:
    if not rows:
        return ""
    lines = ["Previous activity summaries (context only; do not repeat them):"]
    for row in rows:
        lines.append(f"- {stamp(float(row['start_ts']))}: {row['summary']}")
    return "\n".join(lines)


class VLMClient:
    """OpenAI-compatible chat client (Ollama, llama.cpp, OpenRouter, ...)."""

    def __init__(self, base_url: str, model: str, api_key: str = "", timeout: int = 180,
                 max_tokens: int = 8192, client=None):
        self.base_url = (base_url or "").rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        # Output budget for one request. A reasoning model spends it on its trace
        # before the JSON, so it must be well above the (short) answer itself.
        self.max_tokens = max(64, int(max_tokens))
        self._client = client
        self._owns_client = client is None

    @property
    def endpoint(self) -> str:
        if not self.base_url:
            raise VLMError("no VLM endpoint configured (vlm_base_url)")
        return f"{self.base_url}/chat/completions"

    def _sdk_client(self):
        if self._client is None:
            self.endpoint
            self._client = OpenAI(
                base_url=self.base_url,
                api_key=self.api_key or "not-needed",
                timeout=self.timeout,
                max_retries=0,
            )
        return self._client

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None

    @staticmethod
    def _field(obj, name: str, default=None):
        if isinstance(obj, dict):
            return obj.get(name, default)
        return getattr(obj, name, default)

    @classmethod
    def _choice(cls, reply) -> tuple[object, str]:
        """The first choice's message and its finish_reason."""
        try:
            choice = reply.choices[0]
            message = choice.message
        except (AttributeError, IndexError, TypeError) as exc:
            try:
                choice = reply["choices"][0]
                message = choice["message"]
            except (KeyError, IndexError, TypeError):
                raise VLMError(f"unexpected answer shape: {str(reply)[:200]}") from exc
        if not isinstance(message, dict) and not hasattr(message, "content"):
            raise VLMError(f"unexpected answer shape: {str(reply)[:200]}")
        return message, str(cls._field(choice, "finish_reason", "") or "")

    @classmethod
    def _content(cls, message, finish: str = "") -> str:
        content = cls._field(message, "content")
        if isinstance(content, list):  # some providers answer with content parts
            content = "".join(
                text for part in content
                if isinstance((text := cls._field(part, "text", "")), str)
            )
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

    def describe_block(
        self,
        sheets: list[Sheet],
        history: str,
        sampled: list[Frame],
        tiles: int,
        max_samples: int,
    ) -> tuple[str, list[Frame]]:
        """Summarize one block, retrying once with the model's reasoning disabled."""
        try:
            return self._describe_block(sheets, history, sampled, tiles, max_samples, reasoning=True)
        except VLMError as exc:
            log.warning("block summary failed (%s); retrying without reasoning", exc)
            return self._describe_block(sheets, history, sampled, tiles, max_samples, reasoning=False)

    def _describe_block(
        self,
        sheets: list[Sheet],
        history: str,
        sampled: list[Frame],
        tiles: int,
        max_samples: int,
        reasoning: bool = True,
    ) -> tuple[str, list[Frame]]:
        content: list[dict] = [{"type": "text", "text": prompt_for(max_samples)}]
        if history:
            content.append({"type": "text", "text": history})
        for index, sheet in enumerate(sheets):
            content.append({
                "type": "text",
                "text": f"Sheet {index}: {sheet.label()} ({len(sheet.frames)} tiles)",
            })
            content.append({"type": "image_url", "image_url": {"url": data_uri(sheet.path)}})
        params = {
            "model": self.model,
            "temperature": 0.1,
            "max_tokens": self.max_tokens,
            "messages": [{"role": "user", "content": content}],
        }
        if not reasoning:
            # OpenRouter-style switch: answer directly instead of spending the
            # budget on a chain of thought first. Models that do not reason ignore it.
            params["extra_body"] = {"reasoning": {"enabled": False}}
        try:
            reply = self._sdk_client().chat.completions.create(**params)
        except OpenAIError as exc:
            raise VLMError(f"{self.endpoint}: {exc}") from exc
        message, finish = self._choice(reply)
        return self._parse_block(self._content(message, finish), sampled, tiles, max_samples)

    def _parse_block(
        self, text: str, sampled: list[Frame], tiles: int, max_samples: int
    ) -> tuple[str, list[Frame]]:
        payload = extract_json_object(text)
        summary = str(payload.get("summary", "")).strip()
        if not summary:
            raise VLMError(f"the model answered without a summary: {text[:200]}")
        indices = _evidence_indices(payload.get("evidence"), len(sampled), tiles, max_samples)
        evidence = [sampled[index] for index in indices]
        if not evidence and max_samples > 0:
            evidence = sample_frames(sampled, max_samples)
        return summary, evidence


def summarize_new(
    store,
    cfg,
    since: float | None = None,
    until: float | None = None,
    limit: int | None = None,
    force: bool = False,
    progress=None,
    client: VLMClient | None = None,
) -> list[tuple[float, str]]:
    """Summarize uncovered frames in activity blocks. Returns [(datetime, summary)].

    With `force`, summaries overlapping [since, until) are replaced first.
    `progress(dict)` is called with {stage, done, total, message}.
    """
    if force:
        removed = retention.delete_summaries_in_range(store, cfg, since, until)
        if removed:
            log.info("force: removed %d existing summaries in the range", removed)
        rows = store.query_frames(since, until, limit or 4000, order="ASC")
    else:
        rows = store.uncovered_frames(since, until, limit or 4000)
    if not rows:
        if progress:
            progress({"stage": "done", "done": 0, "total": 0, "message": "nothing new to summarize"})
        return []

    frames = [Frame(int(r["id"]), float(r["ts"]), str(r["path"])) for r in rows]
    blocks = blocks_for_frames(frames, cfg.sheet_gap_seconds, MAX_BLOCK_SECONDS)
    tiles = max(1, int(cfg.sheet_columns)) ** 2
    own_client = client is None
    if client is None:
        client = VLMClient(
            cfg.vlm_base_url, cfg.vlm_model, cfg.vlm_api_key, cfg.vlm_timeout_seconds, cfg.vlm_max_tokens
        )
    try:
        results: list[tuple[float, str]] = []
        total = len(blocks)
        done = failed = 0
        last_error = ""
        if progress:
            progress({
                "stage": "blocks",
                "done": 0,
                "total": total,
                "message": f"{len(frames)} frames, {total} blocks",
            })
        for index, block in enumerate(blocks, start=1):
            sampled = sample_frames(block.frames, max(1, int(cfg.summary_max_frames)))
            built = [
                sheet
                for sheet in (
                    build_sheet(group, sheet_path_for(group, cfg), cfg)
                    for group in chunk(sampled, tiles)
                )
                if sheet
            ]
            if not built:
                failed += 1
                done += 1
                last_error = "no readable frame in the block"
                continue
            history_rows = store.history_before(
                block.start_ts,
                block.start_ts - int(cfg.history_max_age_minutes) * 60,
                int(cfg.history_count),
            )
            history = history_text(history_rows)
            if progress:
                progress({
                    "stage": "vlm",
                    "done": done,
                    "total": total,
                    "message": (
                        f"block {index}/{total}: {len(block.frames)} frames, {len(built)} sheet(s)"
                        f" -> {client.model}"
                    ),
                })
            try:
                text, evidence = client.describe_block(
                    built, history, sampled, tiles, int(cfg.samples_per_summary)
                )
            except VLMError as exc:
                log.warning("block %d/%d failed: %s", index, total, exc)
                last_error = str(exc)
                failed += 1
                done += 1
                continue
            samples = _save_samples(evidence, cfg)
            try:
                store.add_summary(
                    block.start_ts,
                    block.end_ts,
                    text,
                    client.model,
                    str(built[0].path),
                    block.frame_ids,
                    samples,
                )
            except Exception:
                retention.unlink_files([path for path, _, _ in samples])
                raise
            results.append((block.start_ts, text))
            log.info("summary %s: %s", stamp(block.start_ts), text)
            done += 1
            if progress:
                progress({
                    "stage": "vlm",
                    "done": done,
                    "total": total,
                    "message": f"{len(results)} summaries stored"
                    + (f", {failed} blocks failed" if failed else ""),
                })
        if failed and not results:
            raise VLMError(f"no block could be summarized; last error: {last_error}")
        if progress:
            progress({
                "stage": "done",
                "done": total,
                "total": total,
                "message": f"{len(results)} summaries over {len(frames)} frames"
                + (f", {failed} blocks failed" if failed else ""),
            })
        return results
    finally:
        if own_client:
            client.close()

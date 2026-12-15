"""Rolling retention: one cutoff, and every file that belongs to it.

Frames and contact sheets expire under the same policy, so the recorder and the
CLI cannot drift apart — both call `purge`. The store contributes rows and
queries only; unlinking files is policy and lives here.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .db import Store

log = logging.getLogger(__name__)

DAY = 86_400.0


@dataclass
class RetentionReport:
    """What a purge removed."""

    frames: int = 0
    freed_bytes: int = 0
    sheets: int = 0


def cutoff(days: float) -> float:
    """The timestamp before which data is expired."""
    return time.time() - max(0.0, float(days)) * DAY


def purge(store: Store, cfg: Config, days: float) -> RetentionReport:
    """Delete frames and contact sheets older than `days`."""
    limit = cutoff(days)
    report = RetentionReport()
    report.frames, report.freed_bytes = _unlink_frames(store, limit)
    report.sheets = _unlink_sheets(cfg, limit)
    prune_empty_dirs(cfg.frames_dir)
    return report


def purge_all(store: Store, cfg: Config) -> RetentionReport:
    """Delete everything: rows, frame files and contact sheets."""
    report = RetentionReport()
    report.frames, report.freed_bytes = _unlink_frames(store, float("inf"))
    report.sheets = _unlink_sheets(cfg, float("inf"))
    store.clear()
    prune_empty_dirs(cfg.frames_dir)
    return report


def prune_empty_dirs(root: Path) -> None:
    """Drop the directory chain left behind by pruning (never the root itself).

    Emptiness is re-checked when each directory is visited: `os.walk(topdown=False)`
    reports the contents it saw when it *entered* the directory, so a parent whose
    only child was just removed still looks non-empty.
    """
    root = Path(root)
    if not root.exists():
        return
    for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
        path = Path(dirpath)
        if path == root:
            continue
        try:
            if not any(path.iterdir()):
                path.rmdir()
        except OSError:
            pass


def _unlink_frames(store: Store, limit: float) -> tuple[int, int]:
    """Unlink every frame before `limit` and drop its row. Returns (frames, bytes)."""
    rows = store.frames_before(limit)
    freed = 0
    for row in rows:
        try:
            os.unlink(row["path"])
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("cannot remove %s: %s", row["path"], exc)
        freed += int(row["bytes"] or 0)
    store.delete_frames([int(row["id"]) for row in rows])
    return len(rows), freed


def _unlink_sheets(cfg: Config, limit: float) -> int:
    """Contact sheets are inputs to the summarizer, not part of the recall."""
    if not cfg.sheets_dir.exists():
        return 0
    removed = 0
    for path in cfg.sheets_dir.rglob("*.jpg"):
        try:
            if path.stat().st_mtime < limit:
                path.unlink()
                removed += 1
        except OSError as exc:
            log.debug("cannot remove sheet %s: %s", path, exc)
    return removed

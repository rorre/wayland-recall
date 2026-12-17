"""Command line interface: daemon, serve, open, status, recall, summarize, purge, selftest."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from . import __version__
from .core import db as dbmod
from .core.config import Config, read_json, read_state

DAY = 86_400.0
EXIT_OK = 0
EXIT_FAILED = 1


def _logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _config(args) -> Config:
    data_dir = getattr(args, "data_dir", None)
    cfg = Config.load(Path(data_dir) / "config.json" if data_dir else None)
    if data_dir:
        cfg.data_dir = data_dir
    return cfg


def _store(cfg: Config, readonly: bool = True):
    if readonly:
        try:
            return dbmod.Store(dbmod.connect(cfg.db_path, readonly=True))
        except FileNotFoundError:
            return None
    return dbmod.Store(dbmod.connect(cfg.db_path))


def _since(days: float | None, hours: float | None = None) -> float | None:
    now = time.time()
    if hours:
        return now - hours * 3600
    if days and days > 0:
        return now - days * DAY
    return None


def _alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# ----------------------------------------------------------------------
# commands
# ----------------------------------------------------------------------
def cmd_daemon(args) -> int:
    from .recording.daemon import Daemon

    cfg = _config(args)
    if args.source:
        cfg.capture_source = args.source
    cfg.save()
    return Daemon(cfg, pattern=args.pattern).run()


def cmd_serve(args) -> int:
    from .webserver import server

    return server.serve(_config(args), port=args.port, idle_seconds=args.idle_seconds)


def cmd_open(args) -> int:
    from .core.launch import open_review

    url = open_review(_config(args))
    print(url)
    return EXIT_OK


def cmd_status(args) -> int:
    from .core.launch import ping

    cfg = _config(args)
    state = read_state(cfg)
    server_info = read_json(cfg.server_state_path)
    store = _store(cfg)
    stats = store.stats() if store else {"frames": 0, "bytes": 0, "first_ts": 0.0, "last_ts": 0.0, "summaries": 0}
    port = int(server_info.get("port") or 0)
    # server.json survives a SIGTERM, so believe the port only if it answers.
    up = ping(port) if port else False
    payload = {
        "data_dir": str(cfg.root),
        "daemon": {
            "pid": state.pid,
            "alive": _alive(state.pid),
            "state": state.state,
            "detail": state.detail,
            "since": state.started_ts,
            "last_frame_ts": state.last_frame_ts,
            "frames_saved": state.frames_saved,
            "paused_until": state.paused_until,
            "restore_token": bool(state.restore_token),
            "portal_version": state.portal_version,
        },
        "store": {**stats, "db": str(cfg.db_path), "retention_days": cfg.retention_days},
        "capture": {
            "source": cfg.capture_source,
            "width": cfg.capture_width,
            "fps": cfg.fps,
            "hash_size": cfg.hash_size,
            "hash_threshold": cfg.hash_threshold,
            "heartbeat_seconds": cfg.heartbeat_seconds,
        },
        "server": {
            "port": port,
            "running": up,
            "idle_seconds": cfg.server_idle_seconds,
        },
        "vlm": {"base_url": cfg.vlm_base_url, "model": cfg.vlm_model, "api_key": bool(cfg.vlm_api_key)},
    }
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
        return EXIT_OK

    daemon = payload["daemon"]
    print(f"data:     {cfg.root}")
    print(
        f"daemon:   {daemon['state'] if daemon['alive'] else 'not running'}"
        + (f" (pid {daemon['pid']})" if daemon["pid"] else "")
        + f" — last frame {_age(daemon['last_frame_ts'])}, {daemon['frames_saved']} saved this run"
    )
    if daemon["detail"]:
        print(f"          {daemon['detail']}")
    print(
        f"capture:  {cfg.capture_source}, {cfg.capture_width}px, {cfg.fps} fps, "
        f"dedup dhash{cfg.hash_size} > {cfg.hash_threshold}"
        + (", restore token saved" if daemon["restore_token"] else ", no restore token yet")
    )
    print(
        f"store:    {stats['frames']} frames ({stats['bytes'] / 1e6:.1f} MB), "
        f"{stats['summaries']} summaries, last {_age(stats['last_ts'])}, retention {cfg.retention_days} days"
    )
    where = f"http://127.0.0.1:{port}/" if up else "not running"
    print(f"server:   {where} (lazy: exits after {cfg.server_idle_seconds}s without a request)")
    print(f"vlm:      {cfg.vlm_model} @ {cfg.vlm_base_url}" + ("" if cfg.vlm_api_key else " (no api key)"))
    return EXIT_OK if daemon["alive"] else EXIT_FAILED


def _age(ts: float) -> str:
    if not ts:
        return "never"
    seconds = max(0, int(time.time() - ts))
    for limit, unit in ((60, "s"), (3600, "m"), (86400, "h")):
        if seconds < limit:
            value = seconds if unit == "s" else seconds // (60 if unit == "m" else 3600)
            return f"{value}{unit} ago"
    return f"{seconds // 86400}d ago"


def cmd_recall(args) -> int:
    """The recall structure: a list of (datetime, concise summary of the action)."""
    cfg = _config(args)
    store = _store(cfg)
    rows = store.recall(since=_since(args.days), limit=args.limit) if store else []
    items = [[float(row["start_ts"]), str(row["summary"])] for row in reversed(rows)]
    if args.json:
        print(json.dumps({"items": items}, indent=2))
        return EXIT_OK
    if not items:
        print("no summaries yet — run `wayland-recall summarize` first")
        return EXIT_OK
    for ts, summary in items:
        print(f"{datetime.fromtimestamp(ts):%Y-%m-%d %H:%M}  {summary}")
    return EXIT_OK


def cmd_summarize(args) -> int:
    from .webserver import summarize

    cfg = _config(args)
    if args.model:
        cfg.vlm_model = args.model
    if args.base_url:
        cfg.vlm_base_url = args.base_url
    store = _store(cfg, readonly=False)
    if store.frame_count() == 0:
        print("no frames captured yet")
        return EXIT_OK

    def progress(info: dict) -> None:
        print(f"  {info.get('message', '')}", file=sys.stderr)

    results = summarize.summarize_new(
        store, cfg, since=_since(args.days, args.hours), limit=args.limit,
        force=args.force, progress=progress,
    )
    for ts, text in results:
        print(f"{datetime.fromtimestamp(ts):%Y-%m-%d %H:%M}  {text}")
    if not results:
        print("nothing new to summarize")
    return EXIT_OK


def cmd_sheets(args) -> int:
    """Render the contact sheets without calling the VLM (debugging aid)."""
    from .webserver import summarize

    cfg = _config(args)
    store = _store(cfg, readonly=False)
    rows = store.uncovered_frames(since=_since(args.days, args.hours), limit=args.limit)
    frames = [summarize.Frame(int(r["id"]), float(r["ts"]), str(r["path"])) for r in rows]
    if not frames:
        print("nothing new to render")
        return EXIT_OK
    tiles = max(1, cfg.sheet_columns) ** 2
    blocks = summarize.blocks_for_frames(frames, cfg.sheet_gap_seconds, summarize.MAX_BLOCK_SECONDS)
    sheets = []
    for block in blocks:
        sampled = summarize.sample_frames(block.frames, max(1, int(cfg.summary_max_frames)))
        sheets.extend(summarize.chunk(sampled, tiles))
    for group in sheets:
        sheet = summarize.build_sheet(group, summarize.sheet_path_for(group, cfg), cfg)
        if sheet:
            print(sheet.path)
    print(f"{len(sheets)} sheets from {len(frames)} frames in {len(blocks)} blocks", file=sys.stderr)
    return EXIT_OK


def cmd_purge(args) -> int:
    from .core import retention

    cfg = _config(args)
    store = _store(cfg, readonly=False)
    if args.all:
        report = retention.purge_all(store, cfg)
        print(
            f"removed {report.frames} frames ({report.freed_bytes / 1e6:.1f} MB), "
            f"{report.sheets} sheets and every summary"
        )
        return EXIT_OK
    report = retention.purge(store, cfg, args.days)
    print(
        f"removed {report.frames} frames ({report.freed_bytes / 1e6:.1f} MB) and "
        f"{report.sheets} sheets older than {args.days} days"
    )
    return EXIT_OK


def cmd_selftest(args) -> int:
    """Drive the real daemon against videotestsrc: capture, dedup, sleep/lock, watchdog."""
    from .recording.daemon import selftest

    cfg = _config(args)
    temporary = not args.data_dir
    if temporary:
        cfg.data_dir = tempfile.mkdtemp(prefix="recall-selftest-")
    rc = selftest(cfg, pattern=args.pattern)
    if temporary and not args.keep:
        shutil.rmtree(cfg.data_dir, ignore_errors=True)
    return rc


# ----------------------------------------------------------------------
# parser
# ----------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wayland-recall",
        description="Wayland activity recorder: 1 fps capture, perceptual dedup, VLM recall.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--data-dir", help="override the data directory (default: $XDG_DATA_HOME/wayland-recall)")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    daemon = sub.add_parser("daemon", help="record the screen (long running, one GLib loop)")
    daemon.add_argument("--source", choices=("portal", "testsrc"), help="capture source (testsrc for debugging)")
    daemon.add_argument("--pattern", default="ball", help="videotestsrc pattern when --source testsrc")
    daemon.set_defaults(func=cmd_daemon)

    serve = sub.add_parser("serve", help="run the review web server in the foreground")
    serve.add_argument("--port", type=int, help="preferred port (default: config server_port)")
    serve.add_argument("--idle-seconds", type=int, help="exit after this long without a request")
    serve.set_defaults(func=cmd_serve)

    open_ui = sub.add_parser("open", help="start the review server if needed and open it")
    open_ui.set_defaults(func=cmd_open)

    status = sub.add_parser("status", help="daemon, capture, store and VLM state")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)

    recall = sub.add_parser("recall", help="print the recall: datetime + concise summary pairs")
    recall.add_argument("--days", type=float, default=7)
    recall.add_argument("--limit", type=int, default=200)
    recall.add_argument("--json", action="store_true")
    recall.set_defaults(func=cmd_recall)

    summarize = sub.add_parser("summarize", help="summarize uncovered frames through the VLM")
    summarize.add_argument("--days", type=float, default=None)
    summarize.add_argument("--hours", type=float, default=None)
    summarize.add_argument("--limit", type=int, default=None)
    summarize.add_argument("--force", action="store_true", help="re-summarize frames that already have one")
    summarize.add_argument("--model", help="override the VLM model")
    summarize.add_argument("--base-url", help="override the OpenAI-compatible endpoint")
    summarize.set_defaults(func=cmd_summarize)

    sheets = sub.add_parser("sheets", help="render contact sheets only (no VLM call)")
    sheets.add_argument("--days", type=float, default=1)
    sheets.add_argument("--hours", type=float, default=None)
    sheets.add_argument("--limit", type=int, default=None)
    sheets.set_defaults(func=cmd_sheets)

    purge = sub.add_parser("purge", help="delete old frames (retention) or everything")
    purge.add_argument("--days", type=float, default=None, help="delete frames older than this")
    purge.add_argument("--all", action="store_true", help="delete every frame and summary")
    purge.set_defaults(func=cmd_purge)

    selftest = sub.add_parser("selftest", help="exercise capture, dedup, sleep/lock and the watchdog")
    selftest.add_argument("--pattern", default="ball", choices=("ball", "black", "snow", "smpte"))
    selftest.add_argument("--keep", action="store_true", help="keep the temporary data directory")
    selftest.set_defaults(func=cmd_selftest)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _logging(args.verbose)
    if getattr(args, "days", None) is None and args.command == "purge":
        args.days = _config(args).retention_days
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())

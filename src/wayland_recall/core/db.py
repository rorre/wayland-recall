"""SQLite storage: schema, queries and writes for frames, summaries and the recall.

No filesystem work happens here — expiring frames and contact sheets is retention
policy and lives in `core.retention`.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

SCHEMA_VERSION = 1

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS frames (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    path    TEXT NOT NULL,
    phash   TEXT NOT NULL,
    width   INTEGER NOT NULL DEFAULT 0,
    height  INTEGER NOT NULL DEFAULT 0,
    bytes   INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_frames_ts ON frames(ts);
CREATE TABLE IF NOT EXISTS summaries (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    start_ts   REAL NOT NULL,
    end_ts     REAL NOT NULL,
    summary    TEXT NOT NULL,
    model      TEXT NOT NULL DEFAULT '',
    sheet_path TEXT NOT NULL DEFAULT '',
    created    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_summaries_start ON summaries(start_ts);
CREATE TABLE IF NOT EXISTS summary_frames (
    summary_id INTEGER NOT NULL REFERENCES summaries(id) ON DELETE CASCADE,
    frame_id   INTEGER NOT NULL REFERENCES frames(id) ON DELETE CASCADE,
    PRIMARY KEY (summary_id, frame_id)
);
CREATE TABLE IF NOT EXISTS summary_samples (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    summary_id INTEGER NOT NULL REFERENCES summaries(id) ON DELETE CASCADE,
    position   INTEGER NOT NULL DEFAULT 0,
    path       TEXT NOT NULL,
    frame_id   INTEGER NOT NULL DEFAULT 0,
    ts         REAL NOT NULL DEFAULT 0,
    created    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_summary_samples_summary ON summary_samples(summary_id);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""

FRAME_COLUMNS = "id, ts, path, phash, width, height, bytes"


def _unique_ids(ids: list[int]) -> list[int]:
    seen: set[int] = set()
    ordered: list[int] = []
    for raw in ids or []:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value not in seen:
            seen.add(value)
            ordered.append(value)
    return ordered


def _backup(conn: sqlite3.Connection, path: Path, version: int) -> Path:
    """Copy the database before an upgrade so a failed migration is recoverable."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak-v{version}-{stamp}")
    suffix = 1
    while backup.exists():
        backup = path.with_name(f"{path.name}.bak-v{version}-{stamp}-{suffix}")
        suffix += 1
    dest = sqlite3.connect(backup)
    try:
        conn.backup(dest)
    finally:
        dest.close()
    return backup


def _migrate(conn: sqlite3.Connection, path: Path, existed: bool) -> None:
    """Create the schema or upgrade an older database in place, idempotently."""
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version >= SCHEMA_VERSION:
        conn.executescript(SCHEMA)
        conn.commit()
        return
    old_tables = False
    if existed:
        row = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'"
            " AND name IN ('frames', 'summaries')"
        ).fetchone()
        old_tables = bool(row and row[0])
    if old_tables:
        conn.commit()
        _backup(conn, path, version)
    conn.executescript(SCHEMA)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def connect(path: Path, readonly: bool = False) -> sqlite3.Connection:
    """Open the recall database. WAL keeps readers and the daemon writer apart."""
    path = Path(path)
    if readonly:
        if not path.exists():
            raise FileNotFoundError(path)
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    else:
        existed = path.exists() and path.stat().st_size > 0
        conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        _migrate(conn, path, existed)
    conn.row_factory = sqlite3.Row
    return conn


class Store:
    """Thin, thread-safe wrapper over the schema (daemon writer + its own readers)."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self._lock = threading.Lock()

    # ---- writes ----------------------------------------------------------
    def add_frame(self, ts: float, path: str, phash: str, width: int, height: int, size: int) -> int:
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO frames (ts, path, phash, width, height, bytes, created)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ts, path, phash, width, height, size, time.time()),
            )
            self.conn.commit()
            return int(cur.lastrowid)

    def add_summary(
        self,
        start_ts: float,
        end_ts: float,
        summary: str,
        model: str = "",
        sheet_path: str = "",
        frame_ids: list[int] | None = None,
        samples: list[tuple[str, int, float]] | None = None,
    ) -> int:
        """Insert a summary, its covered frames and (optional) durable sample copies.

        `samples` is a list of (path, frame_id, ts) in display order.
        """
        with self._lock:
            now = time.time()
            cur = self.conn.execute(
                "INSERT INTO summaries (start_ts, end_ts, summary, model, sheet_path, created)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (start_ts, end_ts, summary, model, sheet_path, now),
            )
            sid = int(cur.lastrowid)
            if frame_ids:
                self.conn.executemany(
                    "INSERT OR IGNORE INTO summary_frames (summary_id, frame_id) VALUES (?, ?)",
                    [(sid, fid) for fid in frame_ids],
                )
            if samples:
                self.conn.executemany(
                    "INSERT INTO summary_samples (summary_id, position, path, frame_id, ts, created)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    [(sid, pos, path, fid, ts, now) for pos, (path, fid, ts) in enumerate(samples)],
                )
            self.conn.commit()
            return sid

    def frames_before(self, cutoff_ts: float) -> list[sqlite3.Row]:
        """Rows (id, path, bytes) of frames older than `cutoff_ts`, oldest first."""
        return self.conn.execute(
            "SELECT id, path, bytes FROM frames WHERE ts < ? ORDER BY ts", (cutoff_ts,)
        ).fetchall()

    def delete_frames(self, frame_ids: list[int]) -> int:
        """Drop those rows (summary_frames cascades); returns the rows removed."""
        if not frame_ids:
            return 0
        with self._lock:
            self.conn.executemany(
                "DELETE FROM frames WHERE id = ?", [(fid,) for fid in frame_ids]
            )
            self.conn.commit()
        return len(frame_ids)

    def clear(self) -> None:
        """Drop every frame, summary and link, then compact the database file."""
        with self._lock:
            self.conn.executescript(
                "DELETE FROM summary_frames; DELETE FROM summaries; DELETE FROM frames;"
            )
            self.conn.commit()
            self.conn.execute("VACUUM")

    def update_summary(self, summary_id: int, text: str) -> bool:
        with self._lock:
            cur = self.conn.execute(
                "UPDATE summaries SET summary = ? WHERE id = ?", (text, int(summary_id))
            )
            self.conn.commit()
            return cur.rowcount > 0

    def summary(self, summary_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT id, start_ts, end_ts, summary, model, sheet_path, created"
            " FROM summaries WHERE id = ?",
            (int(summary_id),),
        ).fetchone()

    def summaries_by_ids(self, summary_ids: list[int]) -> list[sqlite3.Row]:
        ids = _unique_ids(summary_ids)
        if not ids:
            return []
        rows: list[sqlite3.Row] = []
        for start in range(0, len(ids), 500):
            part = ids[start : start + 500]
            marks = ",".join("?" for _ in part)
            rows.extend(
                self.conn.execute(
                    "SELECT id, start_ts, end_ts, summary, model, sheet_path, created"
                    f" FROM summaries WHERE id IN ({marks}) ORDER BY start_ts",
                    part,
                ).fetchall()
            )
        return rows

    def summaries_in_range(
        self, since: float | None = None, until: float | None = None
    ) -> list[sqlite3.Row]:
        """Summaries overlapping [since, until): start_ts < until and end_ts > since."""
        where, args = [], []
        if until is not None:
            where.append("start_ts < ?")
            args.append(float(until))
        if since is not None:
            where.append("end_ts > ?")
            args.append(float(since))
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        return self.conn.execute(
            "SELECT id, start_ts, end_ts, summary, model, sheet_path, created"
            f" FROM summaries {clause} ORDER BY start_ts",
            tuple(args),
        ).fetchall()

    def delete_summaries(self, summary_ids: list[int]) -> int:
        ids = _unique_ids(summary_ids)
        if not ids:
            return 0
        with self._lock:
            self.conn.executemany("DELETE FROM summaries WHERE id = ?", [(sid,) for sid in ids])
            self.conn.commit()
        return len(ids)

    def sample_paths(self, summary_ids: list[int]) -> list[str]:
        ids = _unique_ids(summary_ids)
        if not ids:
            return []
        paths: list[str] = []
        for start in range(0, len(ids), 500):
            part = ids[start : start + 500]
            marks = ",".join("?" for _ in part)
            rows = self.conn.execute(
                f"SELECT path FROM summary_samples WHERE summary_id IN ({marks})", part
            ).fetchall()
            paths.extend(str(row["path"]) for row in rows)
        return paths

    def samples_for(self, summary_ids: list[int]) -> dict[int, list[sqlite3.Row]]:
        ids = _unique_ids(summary_ids)
        result: dict[int, list[sqlite3.Row]] = {}
        if not ids:
            return result
        for start in range(0, len(ids), 500):
            part = ids[start : start + 500]
            marks = ",".join("?" for _ in part)
            rows = self.conn.execute(
                "SELECT id, summary_id, position, path, frame_id, ts FROM summary_samples"
                f" WHERE summary_id IN ({marks}) ORDER BY summary_id, position",
                part,
            ).fetchall()
            for row in rows:
                result.setdefault(int(row["summary_id"]), []).append(row)
        return result

    def sample(self, sample_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT id, summary_id, path, frame_id, ts FROM summary_samples WHERE id = ?",
            (int(sample_id),),
        ).fetchone()

    def all_sample_paths(self) -> list[str]:
        rows = self.conn.execute("SELECT path FROM summary_samples").fetchall()
        return [str(row["path"]) for row in rows]

    def history_before(
        self, before_ts: float, min_start_ts: float, limit: int
    ) -> list[sqlite3.Row]:
        """Up to `limit` summaries ending before `before_ts`, oldest first."""
        limit = int(limit)
        if limit <= 0:
            return []
        rows = self.conn.execute(
            "SELECT id, start_ts, end_ts, summary FROM summaries"
            " WHERE end_ts <= ? AND start_ts >= ? ORDER BY start_ts DESC, id DESC LIMIT ?",
            (float(before_ts), float(min_start_ts), limit),
        ).fetchall()
        return list(reversed(rows))

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (key, value),
            )
            self.conn.commit()

    def get_meta(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
        return row["v"] if row else default

    # ---- reads -----------------------------------------------------------
    def query_frames(
        self,
        since: float | None = None,
        until: float | None = None,
        limit: int | None = 500,
        order: str = "DESC",
    ) -> list[sqlite3.Row]:
        where, args = [], []
        if since is not None:
            where.append("ts >= ?")
            args.append(since)
        if until is not None:
            where.append("ts < ?")
            args.append(until)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        order = "DESC" if order.upper() != "ASC" else "ASC"
        limit_clause, limit_args = ("", ()) if limit is None else (" LIMIT ?", (int(limit),))
        sql = f"SELECT {FRAME_COLUMNS} FROM frames {clause} ORDER BY ts {order}{limit_clause}"
        return self.conn.execute(sql, (*args, *limit_args)).fetchall()

    def frame(self, frame_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            f"SELECT {FRAME_COLUMNS} FROM frames WHERE id = ?", (frame_id,)
        ).fetchone()

    def frame_count(self, since: float | None = None) -> int:
        if since is None:
            row = self.conn.execute("SELECT COUNT(*) AS n FROM frames").fetchone()
        else:
            row = self.conn.execute("SELECT COUNT(*) AS n FROM frames WHERE ts >= ?", (since,)).fetchone()
        return int(row["n"])

    def uncovered_frames(
        self,
        since: float | None = None,
        until: float | None = None,
        limit: int | None = 4000,
    ) -> list[sqlite3.Row]:
        """Frames that no summary covers yet, oldest first."""
        where, args = ["f.id NOT IN (SELECT frame_id FROM summary_frames)"], []
        if since is not None:
            where.append("f.ts >= ?")
            args.append(since)
        if until is not None:
            where.append("f.ts < ?")
            args.append(until)
        limit_clause, limit_args = ("", ()) if limit is None else (" LIMIT ?", (int(limit),))
        sql = (
            f"SELECT {', '.join('f.' + c for c in FRAME_COLUMNS.split(', '))}"
            f" FROM frames f WHERE {' AND '.join(where)} ORDER BY f.ts ASC{limit_clause}"
        )
        return self.conn.execute(sql, (*args, *limit_args)).fetchall()

    def recall(
        self, since: float | None = None, limit: int = 500, offset: int = 0
    ) -> list[sqlite3.Row]:
        """The recall: (datetime, concise summary of the action) pairs."""
        args: list = []
        clause = ""
        if since is not None:
            clause = "WHERE start_ts >= ?"
            args.append(since)
        sql = (
            "SELECT id, start_ts, end_ts, summary, model, sheet_path FROM summaries"
            f" {clause} ORDER BY start_ts DESC LIMIT ? OFFSET ?"
        )
        return self.conn.execute(sql, (*args, int(limit), int(offset))).fetchall()

    def recall_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) AS n FROM summaries").fetchone()["n"])

    def days(self, limit: int = 60) -> list[sqlite3.Row]:
        sql = (
            "SELECT date(ts, 'unixepoch', 'localtime') AS day, COUNT(*) AS n, MIN(ts) AS first,"
            " MAX(ts) AS last FROM frames GROUP BY day ORDER BY day DESC LIMIT ?"
        )
        return self.conn.execute(sql, (int(limit),)).fetchall()

    def stats(self) -> dict:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(bytes), 0) AS total, MIN(ts) AS first,"
            " MAX(ts) AS last FROM frames"
        ).fetchone()
        return {
            "frames": int(row["n"]),
            "bytes": int(row["total"]),
            "first_ts": float(row["first"] or 0.0),
            "last_ts": float(row["last"] or 0.0),
            "summaries": self.recall_count(),
        }

    def last_summary_end(self) -> float:
        row = self.conn.execute("SELECT MAX(end_ts) AS t FROM summaries").fetchone()
        return float(row["t"] or 0.0)

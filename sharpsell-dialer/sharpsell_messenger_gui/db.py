"""SQLite tracking (messenger.db) and skip_list.csv support."""

from __future__ import annotations

import csv
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any


class MessengerDB:
    """SQLite store for sends and skip_list."""

    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sends (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                cre_key TEXT NOT NULL,
                name TEXT NOT NULL,
                store TEXT NOT NULL,
                modules TEXT NOT NULL,
                round_id TEXT NOT NULL,
                status TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                screenshot_path TEXT NOT NULL DEFAULT '',
                tick_state TEXT NOT NULL DEFAULT 'none',
                tick_checked_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS skip_list (
                cre_key TEXT PRIMARY KEY,
                reason TEXT NOT NULL DEFAULT '',
                added_at TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def record_send(
        self,
        *,
        ts: str,
        cre_key: str,
        name: str,
        store: str,
        modules: str,
        round_id: str,
        status: str,
        reason: str = "",
        screenshot_path: str = "",
        tick_state: str = "none",
        tick_checked_at: str = "",
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO sends (
                ts, cre_key, name, store, modules, round_id,
                status, reason, screenshot_path, tick_state, tick_checked_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts, cre_key, name, store, modules, round_id,
                status, reason, screenshot_path, tick_state, tick_checked_at,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def sends_today_count(self, cre_key: str, today_iso: str, statuses: tuple[str, ...] = ("sent", "unknown")) -> int:
        placeholders = ",".join("?" for _ in statuses)
        row = self.conn.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM sends
            WHERE cre_key = ? AND ts LIKE ? AND status IN ({placeholders})
            """,
            (cre_key, f"{today_iso}%", *statuses),
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def last_send_time(self, cre_key: str, statuses: tuple[str, ...] = ("sent", "unknown")) -> datetime | None:
        placeholders = ",".join("?" for _ in statuses)
        row = self.conn.execute(
            f"""
            SELECT ts FROM sends
            WHERE cre_key = ? AND status IN ({placeholders})
            ORDER BY ts DESC LIMIT 1
            """,
            (cre_key, *statuses),
        ).fetchone()
        if not row:
            return None
        try:
            return datetime.fromisoformat(row["ts"])
        except ValueError:
            return None

    def sent_today_rows(self, today_iso: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM sends
            WHERE ts LIKE ? AND status = 'sent'
            ORDER BY ts ASC
            """,
            (f"{today_iso}%",),
        ).fetchall()
        return [dict(r) for r in rows]

    def update_tick_state(self, send_id: int, tick_state: str, checked_at: str) -> None:
        self.conn.execute(
            "UPDATE sends SET tick_state = ?, tick_checked_at = ? WHERE id = ?",
            (tick_state, checked_at, send_id),
        )
        self.conn.commit()

    def add_skip(self, cre_key: str, reason: str = "manual opt-out", added_at: str | None = None) -> None:
        ts = added_at or datetime.now().isoformat(timespec="seconds")
        self.conn.execute(
            """
            INSERT INTO skip_list (cre_key, reason, added_at)
            VALUES (?, ?, ?)
            ON CONFLICT(cre_key) DO UPDATE SET reason=excluded.reason, added_at=excluded.added_at
            """,
            (cre_key.strip().lower(), reason, ts),
        )
        self.conn.commit()

    def list_skips(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT cre_key, reason, added_at FROM skip_list ORDER BY added_at DESC").fetchall()
        return [dict(r) for r in rows]

    def is_skipped(self, cre_key: str, name: str = "", skip_csv_path: Path | None = None) -> bool:
        keys = {cre_key.strip().lower()}
        if name.strip():
            keys.add(name.strip().lower())
        placeholders = ",".join("?" for _ in keys)
        row = self.conn.execute(
            f"SELECT 1 FROM skip_list WHERE lower(cre_key) IN ({placeholders}) LIMIT 1",
            tuple(keys),
        ).fetchone()
        if row:
            return True
        if skip_csv_path and skip_csv_path.exists():
            return cre_in_skip_csv(skip_csv_path, keys)
        return False

    def today_report(self, today_iso: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM sends WHERE ts LIKE ? ORDER BY id ASC",
            (f"{today_iso}%",),
        ).fetchall()
        return [dict(r) for r in rows]

    def export_round_csv(self, round_id: str, out_csv: Path) -> Path:
        rows = self.conn.execute(
            "SELECT * FROM sends WHERE round_id = ? ORDER BY id ASC",
            (round_id,),
        ).fetchall()
        out_csv.parent.mkdir(parents=True, exist_ok=True)
        cols = ["id", "ts", "cre_key", "name", "store", "modules", "round_id",
                "status", "reason", "screenshot_path", "tick_state", "tick_checked_at"]
        with out_csv.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(cols)
            for r in rows:
                w.writerow([r[c] for c in cols])
        return out_csv


def cre_in_skip_csv(csv_path: Path, candidate_keys: set[str]) -> bool:
    """Check hand-maintained skip_list.csv (supports headered or single-column CSV)."""
    try:
        lines = csv_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return False
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        first_cell = s.split(",", 1)[0].strip().strip('"').lower()
        if first_cell in ("cre_key", "name", "phone"):
            continue
        if first_cell in candidate_keys:
            return True
    return False

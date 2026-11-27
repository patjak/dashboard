"""Local SQLite storage: topics, per-item notes/pins, the work journal, and a fetch cache."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from dashboard.models import Activity, Item, JournalEntry, Topic

SCHEMA = """
CREATE TABLE IF NOT EXISTS topics (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    title   TEXT NOT NULL,
    status  TEXT NOT NULL DEFAULT 'open',
    notes   TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS annotations (
    key     TEXT PRIMARY KEY,
    pinned  INTEGER NOT NULL DEFAULT 0,
    note    TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS journal (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    text       TEXT NOT NULL,
    rating     TEXT NOT NULL DEFAULT 'GREEN',
    item_key   TEXT NOT NULL DEFAULT '',
    item_ref   TEXT NOT NULL DEFAULT '',
    item_title TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS journal_ts ON journal (ts);
-- Changes to local topics, so they can show up in the weekly report.
CREATE TABLE IF NOT EXISTS topic_events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT NOT NULL,
    topic_id INTEGER NOT NULL,
    title    TEXT NOT NULL,
    text     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cache (
    source  TEXT PRIMARY KEY,
    fetched TEXT NOT NULL,
    items   TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path | str):
        if isinstance(path, Path):
            path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # Topics

    def topics(self, include_done: bool = True) -> list[Topic]:
        sql = "SELECT * FROM topics"
        if not include_done:
            sql += " WHERE status != 'done'"
        sql += " ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'open' THEN 1 ELSE 2 END, updated DESC"
        return [Topic(**dict(row)) for row in self.db.execute(sql)]

    def topic(self, topic_id: int) -> Topic | None:
        row = self.db.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
        return Topic(**dict(row)) if row else None

    def add_topic(self, title: str, notes: str = "", status: str = "open") -> Topic:
        ts = now()
        with self.db:
            cur = self.db.execute(
                "INSERT INTO topics (title, status, notes, created, updated) VALUES (?, ?, ?, ?, ?)",
                (title, status, notes, ts, ts),
            )
            self._topic_event(cur.lastrowid, title, "Started")
        return self.topic(cur.lastrowid)

    def update_topic(self, topic_id: int, **fields) -> None:
        allowed = {k: v for k, v in fields.items() if k in ("title", "status", "notes")}
        if not allowed:
            return
        old = self.topic(topic_id)
        allowed["updated"] = now()
        assignments = ", ".join(f"{k} = ?" for k in allowed)
        with self.db:
            self.db.execute(
                f"UPDATE topics SET {assignments} WHERE id = ?", (*allowed.values(), topic_id)
            )
            if old and allowed.get("status", old.status) != old.status:
                text = "Done" if allowed["status"] == "done" else f"Status: {old.status} -> {allowed['status']}"
                self._topic_event(topic_id, allowed.get("title", old.title), text)

    def _topic_event(self, topic_id: int, title: str, text: str) -> None:
        self.db.execute(
            "INSERT INTO topic_events (ts, topic_id, title, text) VALUES (?, ?, ?, ?)",
            (now(), topic_id, title, text),
        )

    def topic_activities(self, start: str, end: str) -> list[Activity]:
        rows = self.db.execute(
            "SELECT * FROM topic_events WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end)
        )
        return [
            Activity(key=f"topic:{r['topic_id']}", ref="", title=r["title"], when=r["ts"], text=r["text"])
            for r in rows
        ]

    def delete_topic(self, topic_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM topics WHERE id = ?", (topic_id,))
            self.db.execute("DELETE FROM annotations WHERE key = ?", (f"topic:{topic_id}",))

    # Journal

    def add_journal(self, text: str, rating: str = "GREEN", item_key: str = "",
                    item_ref: str = "", item_title: str = "", ts: str | None = None) -> JournalEntry:
        with self.db:
            cur = self.db.execute(
                "INSERT INTO journal (ts, text, rating, item_key, item_ref, item_title) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (ts or now(), text, rating, item_key, item_ref, item_title),
            )
        return self.journal_entry(cur.lastrowid)

    def journal_entry(self, entry_id: int) -> JournalEntry | None:
        row = self.db.execute("SELECT * FROM journal WHERE id = ?", (entry_id,)).fetchone()
        return JournalEntry(**dict(row)) if row else None

    def journal(self, start: str = "", end: str = "9999") -> list[JournalEntry]:
        """Entries with start <= ts < end (ISO strings in UTC), newest first."""
        rows = self.db.execute(
            "SELECT * FROM journal WHERE ts >= ? AND ts < ? ORDER BY ts DESC", (start, end)
        )
        return [JournalEntry(**dict(row)) for row in rows]

    def update_journal(self, entry_id: int, text: str, rating: str) -> None:
        with self.db:
            self.db.execute("UPDATE journal SET text = ?, rating = ? WHERE id = ?", (text, rating, entry_id))

    def delete_journal(self, entry_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM journal WHERE id = ?", (entry_id,))

    # Annotations on remote items

    def annotation(self, key: str) -> tuple[bool, str]:
        row = self.db.execute("SELECT pinned, note FROM annotations WHERE key = ?", (key,)).fetchone()
        return (bool(row["pinned"]), row["note"]) if row else (False, "")

    def annotations(self) -> dict[str, tuple[bool, str]]:
        return {
            row["key"]: (bool(row["pinned"]), row["note"])
            for row in self.db.execute("SELECT * FROM annotations")
        }

    def set_pinned(self, key: str, pinned: bool) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO annotations (key, pinned) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET pinned = excluded.pinned",
                (key, int(pinned)),
            )

    def set_note(self, key: str, note: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO annotations (key, note) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET note = excluded.note",
                (key, note),
            )

    # Cache of the last successful fetch per source

    def save_cache(self, source: str, items: list[Item]) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO cache (source, fetched, items) VALUES (?, ?, ?)",
                (source, now(), json.dumps([i.to_dict() for i in items])),
            )

    def load_cache(self, source: str) -> tuple[str, list[Item]] | None:
        row = self.db.execute("SELECT fetched, items FROM cache WHERE source = ?", (source,)).fetchone()
        if not row:
            return None
        return row["fetched"], [Item.from_dict(d) for d in json.loads(row["items"])]

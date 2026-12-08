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
-- Bugs and packages I chose to follow (imported from the old dashboard).
CREATE TABLE IF NOT EXISTS tracked (
    key   TEXT PRIMARY KEY,
    ref   TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    added TEXT NOT NULL
);
-- Kernel git fixes backported per release (imported from the old dashboard).
CREATE TABLE IF NOT EXISTS gitfixes (
    hash    TEXT NOT NULL,
    release TEXT NOT NULL,
    subject TEXT NOT NULL,
    date    TEXT NOT NULL,
    status  TEXT NOT NULL,
    PRIMARY KEY (hash, release)
);
-- CVE backport tracking: the last check-kernel-fix run per CVE ...
CREATE TABLE IF NOT EXISTS cves (
    cve        TEXT PRIMARY KEY,
    bug        TEXT NOT NULL DEFAULT '',
    title      TEXT NOT NULL DEFAULT '',
    cvss       TEXT NOT NULL DEFAULT '',
    summary    TEXT NOT NULL DEFAULT '',   -- the script's verdict line
    output     TEXT NOT NULL DEFAULT '',   -- full script output
    checked_at TEXT NOT NULL DEFAULT '',
    mine       INTEGER NOT NULL DEFAULT 1, -- its bug is assigned to me now
    released_at TEXT NOT NULL DEFAULT '',  -- when it stopped being mine
    handled_at TEXT NOT NULL DEFAULT '',   -- when I handed it back ("Mark as handled")
    deadline   TEXT NOT NULL DEFAULT ''    -- the bug's deadline (YYYY-MM-DD), from Bugzilla
);
-- ... and the state per branch. pushed_at/merged_at come from git when known.
CREATE TABLE IF NOT EXISTS cve_branches (
    cve       TEXT NOT NULL,
    branch    TEXT NOT NULL,
    state     TEXT NOT NULL,              -- needed, maybe, pushed, merged
    pushed_at TEXT NOT NULL DEFAULT '',
    merged_at TEXT NOT NULL DEFAULT '',
    applies   TEXT NOT NULL DEFAULT '',   -- the upstream commit applies: clean, conflicts, breaks ('' unknown)
    applies_commit TEXT NOT NULL DEFAULT '',  -- ... that commit
    applies_base   TEXT NOT NULL DEFAULT '',  -- ... on this commit of origin/<branch>
    applies_at     TEXT NOT NULL DEFAULT '',  -- ... tried then
    PRIMARY KEY (cve, branch)
);
-- Weekly reports mailed (dashboard.mail).
CREATE TABLE IF NOT EXISTS mail_sent (
    id         INTEGER PRIMARY KEY,
    sent_at    TEXT NOT NULL,
    period     TEXT NOT NULL,              -- e.g. 2026-W48 or 2026-W46..2026-W48
    kind       TEXT NOT NULL,              -- test, list, other
    recipients TEXT NOT NULL,
    subject    TEXT NOT NULL,
    message_id TEXT NOT NULL DEFAULT ''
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
        self._add_columns("cves", {"mine": "INTEGER NOT NULL DEFAULT 1", "released_at": "TEXT NOT NULL DEFAULT ''",
                                   "handled_at": "TEXT NOT NULL DEFAULT ''", "deadline": "TEXT NOT NULL DEFAULT ''"})
        self._add_columns("cve_branches", dict.fromkeys(("applies", "applies_commit", "applies_base", "applies_at"),
                                                         "TEXT NOT NULL DEFAULT ''"))
        self._add_columns("mail_sent", {"body": "TEXT NOT NULL DEFAULT ''"})  # the text as mailed

    def _add_columns(self, table: str, columns: dict[str, str]) -> None:
        """Columns newer versions added to an existing database."""
        have = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
        with self.db:
            for name, decl in columns.items():
                if name not in have:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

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

    def add_topic(self, title: str, notes: str = "", status: str = "open",
                  created: str | None = None, updated: str | None = None) -> Topic:
        """Create a topic. With ``created`` (an import), no "Started" event is logged."""
        ts = now()
        with self.db:
            cur = self.db.execute(
                "INSERT INTO topics (title, status, notes, created, updated) VALUES (?, ?, ?, ?, ?)",
                (title, status, notes, created or ts, updated or created or ts),
            )
            if created is None:
                self._topic_event(cur.lastrowid, title, "Started")
        return self.topic(cur.lastrowid)

    def find_topic(self, title: str, created: str) -> Topic | None:
        row = self.db.execute(
            "SELECT * FROM topics WHERE title = ? AND created = ?", (title, created)
        ).fetchone()
        return Topic(**dict(row)) if row else None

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

    def has_journal(self, ts: str, item_key: str, text: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM journal WHERE ts = ? AND item_key = ? AND text = ?", (ts, item_key, text)
        ).fetchone() is not None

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

    # Tracked items and git fixes

    def track(self, key: str, ref: str, title: str = "", added: str | None = None) -> bool:
        """Remember an item; an existing one only gets a missing title filled in. True if new."""
        with self.db:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO tracked (key, ref, title, added) VALUES (?, ?, ?, ?)",
                (key, ref, title, added or now()),
            )
            if not cur.rowcount and title:
                self.db.execute("UPDATE tracked SET title = ? WHERE key = ? AND title = ''", (title, key))
        return bool(cur.rowcount)

    def tracked(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM tracked ORDER BY added")]

    def add_gitfix(self, hash: str, release: str, subject: str, date: str, status: str) -> bool:
        with self.db:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO gitfixes (hash, release, subject, date, status) VALUES (?, ?, ?, ?, ?)",
                (hash, release, subject, date, status),
            )
        return bool(cur.rowcount)

    def hidden_gitfixes(self) -> set[tuple[str, str]]:
        """(first 12 digits of the commit, branch) of fixes hidden on the Git-fixes tab."""
        rows = self.db.execute("SELECT hash, release FROM gitfixes WHERE status = 'HIDDEN'")
        return {(r["hash"][:12], r["release"]) for r in rows}

    def hide_gitfix(self, commit: str, branches: list[str], subject: str, hide: bool = True) -> None:
        with self.db:
            for branch in branches:
                if hide:
                    self.db.execute("INSERT INTO gitfixes (hash, release, subject, date, status) "
                                    "VALUES (?, ?, ?, ?, 'HIDDEN') ON CONFLICT DO UPDATE SET status = 'HIDDEN'",
                                    (commit, branch, subject, now()))
                else:
                    self.db.execute("DELETE FROM gitfixes WHERE substr(hash, 1, 12) = ? AND release = ? "
                                    "AND status = 'HIDDEN'", (commit[:12], branch))

    # CVE tracking

    def cve(self, cve: str) -> dict | None:
        row = self.db.execute("SELECT * FROM cves WHERE cve = ?", (cve,)).fetchone()
        return dict(row) if row else None

    def cves(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM cves ORDER BY cve DESC")]

    def save_cve(self, cve: str, **fields) -> None:
        allowed = {k: v for k, v in fields.items()
                   if k in ("bug", "title", "cvss", "summary", "output", "checked_at", "mine", "released_at",
                            "handled_at", "deadline")}
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO cves (cve) VALUES (?)", (cve,))
            if allowed:
                assignments = ", ".join(f"{k} = ?" for k in allowed)
                self.db.execute(f"UPDATE cves SET {assignments} WHERE cve = ?", (*allowed.values(), cve))

    def set_cve_assignment(self, mine: dict[str, dict]) -> None:
        """Record which tracked CVEs are mine now (``mine``: {cve: {"bug", "title"}} of my current bugs).

        New ones are added; ones no longer in ``mine`` are kept (to watch) but marked as not mine.
        """
        stamp = now()
        with self.db:
            for cve, info in mine.items():
                self.db.execute("INSERT OR IGNORE INTO cves (cve) VALUES (?)", (cve,))
                self.db.execute("UPDATE cves SET mine = 1, released_at = '', bug = ?, title = ?, deadline = ? "
                                "WHERE cve = ?", (info.get("bug", ""), info.get("title", ""),
                                                  info.get("deadline", ""), cve))
            for row in self.db.execute("SELECT cve FROM cves WHERE mine = 1").fetchall():
                if row["cve"] not in mine:
                    self.db.execute("UPDATE cves SET mine = 0, released_at = ? WHERE cve = ?", (stamp, row["cve"]))

    def record_sent(self, period: str, kind: str, recipients: str, subject: str, message_id: str,
                    body: str = "") -> None:
        with self.db:
            self.db.execute("INSERT INTO mail_sent (sent_at, period, kind, recipients, subject, message_id, body) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)", (now(), period, kind, recipients, subject, message_id,
                                                             body))

    def all_sent(self) -> list[dict]:
        """Every mailed report, newest first."""
        return [dict(r) for r in self.db.execute("SELECT * FROM mail_sent ORDER BY sent_at DESC, id DESC")]

    def sent(self, period: str) -> list[dict]:
        """Mails of the report for ``period``, oldest first."""
        rows = self.db.execute("SELECT * FROM mail_sent WHERE period = ? ORDER BY sent_at", (period,))
        return [dict(r) for r in rows]

    def cve_branches(self, cve: str | None = None) -> list[dict]:
        if cve is None:
            rows = self.db.execute("SELECT * FROM cve_branches ORDER BY cve, branch")
        else:
            rows = self.db.execute("SELECT * FROM cve_branches WHERE cve = ? ORDER BY branch", (cve,))
        return [dict(r) for r in rows]

    def set_cve_branches(self, cve: str, branches: list[dict]) -> None:
        """Replace a CVE's branch states with ``branches`` (dicts with branch, state, pushed_at, merged_at)."""
        with self.db:
            self.db.execute("DELETE FROM cve_branches WHERE cve = ?", (cve,))
            self.db.executemany(
                "INSERT INTO cve_branches (cve, branch, state, pushed_at, merged_at, applies, applies_commit, "
                "applies_base, applies_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(cve, b["branch"], b["state"], b.get("pushed_at", ""), b.get("merged_at", ""), b.get("applies", ""),
                  b.get("applies_commit", ""), b.get("applies_base", ""), b.get("applies_at", "")) for b in branches],
            )

    def cve_activities(self, start: str, end: str) -> list[Activity]:
        """Pushes and merges within [start, end), filed under the CVE's bug for the report."""
        rows = self.db.execute(
            "SELECT b.*, c.bug, c.title FROM cve_branches b JOIN cves c USING (cve) "
            "WHERE (b.pushed_at >= ? AND b.pushed_at < ?) OR (b.merged_at >= ? AND b.merged_at < ?)",
            (start, end, start, end),
        )
        out = []
        for r in rows:
            key, ref = (f"bugzilla:{r['bug']}", f"Bug {r['bug']}") if r["bug"] else (f"cve:{r['cve']}", r["cve"])
            if start <= r["pushed_at"] < end:
                out.append(Activity(key, ref, r["title"], r["pushed_at"], f"Pushed to for-next: {r['branch']}"))
            if start <= r["merged_at"] < end:
                out.append(Activity(key, ref, r["title"], r["merged_at"], f"Merged into: {r['branch']}"))
        return out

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

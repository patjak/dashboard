"""Import the old dashboard's ``~/.dashboard.xml`` into the SQLite store.

The XML file (shared by the PHP and the first Python version) is only read.
Its dated entries on bugs, topics and packages become journal entries, so
they show up in weekly reports for the weeks they were written. Importing
twice adds nothing new.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dashboard.models import package_label
from dashboard.store import Store

LEGACY_PATH = Path.home() / ".dashboard.xml"
# Topics never got a status in the old dashboard; ones without an entry in
# this many weeks are imported as done.
ACTIVE_WEEKS = 8
# For the odd topic without any date; fixed so re-imports still match it.
NO_DATE = "1970-01-01T00:00:00+00:00"


def parse_date(text: str | None) -> str | None:
    """Old dates are local "YYYY-MM-DD HH:MM:SS" or "YYYY-MM-DD"; return UTC ISO like the Store."""
    text = (text or "").strip()
    for fmt, noon in (("%Y-%m-%d %H:%M:%S", False), ("%Y-%m-%d", True)):
        try:
            ts = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if noon:  # date only: keep it safely inside the day
            ts = ts.replace(hour=12)
        return ts.astimezone().astimezone(timezone.utc).isoformat(timespec="seconds")
    return None


@dataclass
class Note:
    ts: str
    text: str


@dataclass
class LegacyItem:
    kind: str  # "bug", "topic", "package"
    key: str  # bugzilla:123, obs:prj/pkg; topics get theirs on import
    ref: str
    title: str
    created: str | None = None
    notes: list[Note] = field(default_factory=list)


@dataclass
class LegacyData:
    items: list[LegacyItem]
    gitfixes: list[dict]
    skipped: int = 0  # entries without a usable date or text


def _notes(el: ET.Element, data: LegacyData) -> list[Note]:
    notes = []
    for entry in el.findall("entry"):
        ts, text = parse_date(entry.findtext("date")), (entry.findtext("text") or "").strip()
        if ts and text:
            notes.append(Note(ts, text))
        else:
            data.skipped += 1
    return notes


def parse(path: Path = LEGACY_PATH) -> LegacyData:
    root = ET.parse(path).getroot()
    data = LegacyData(items=[], gitfixes=[])
    for bug in root.findall("bug"):
        bug_id = (bug.findtext("id") or "").strip()
        if bug_id.isdigit():
            data.items.append(LegacyItem("bug", f"bugzilla:{bug_id}", f"Bug {bug_id}", "", notes=_notes(bug, data)))
    for topic in root.findall("topic"):
        title = (topic.findtext("title") or "").strip()
        if title:
            data.items.append(LegacyItem("topic", "", "", title, parse_date(topic.findtext("date")),
                                         _notes(topic, data)))
    for pkg in root.findall("package"):
        project, name = (pkg.findtext("project") or "").strip(), (pkg.findtext("package") or "").strip()
        if project and name:
            ref, title = package_label(project, name)
            data.items.append(LegacyItem("package", f"obs:{project}/{name}", ref, title, notes=_notes(pkg, data)))
    for fix in root.findall("gitfix"):
        data.gitfixes.append({f: (fix.findtext(f) or "").strip()
                              for f in ("hash", "release", "subject", "date", "status")})
    # <login><apikey> is deliberately not imported: ~/.bugzillarc holds the key now.
    return data


@dataclass
class ImportStats:
    topics: int = 0
    tracked: int = 0
    journal: int = 0
    gitfixes: int = 0
    done_topics: int = 0


def import_into(store: Store, data: LegacyData, titles: dict[str, str] | None = None,
                today: date | None = None) -> ImportStats:
    """Copy ``data`` into ``store``. ``titles`` maps item keys to fetched titles (bug summaries)."""
    titles = titles or {}
    cutoff = datetime.combine((today or date.today()) - timedelta(weeks=ACTIVE_WEEKS), datetime.min.time(),
                              timezone.utc).isoformat()
    stats = ImportStats()
    for item in data.items:
        title = titles.get(item.key, item.title)
        if item.kind == "topic":
            latest = max([n.ts for n in item.notes] + [item.created or ""]) or None
            created = item.created or latest or NO_DATE
            topic = store.find_topic(title, created)
            if topic is None:
                status = "open" if latest and latest >= cutoff else "done"
                topic = store.add_topic(title, status=status, created=created, updated=latest or created)
                stats.topics += 1
                stats.done_topics += status == "done"
            key, ref = topic.key, ""
        else:
            first = min((n.ts for n in item.notes), default=None)
            stats.tracked += store.track(item.key, item.ref, title, added=first)
            key, ref = item.key, item.ref
        for note in item.notes:
            if not store.has_journal(note.ts, key, note.text):
                store.add_journal(note.text, "GREEN", key, ref, title, ts=note.ts)
                stats.journal += 1
    for fix in data.gitfixes:
        if fix["hash"] and fix["release"]:
            stats.gitfixes += store.add_gitfix(fix["hash"], fix["release"], fix["subject"],
                                               parse_date(fix["date"]) or fix["date"], fix["status"])
    return stats

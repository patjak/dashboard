"""Weekly report in the SUSE Labs format: items grouped under [RED]/[YELLOW]/[GREEN].

A report covers one or more whole weeks (Monday to Sunday, local time), by
default last week since reports go out on Mondays. The draft is built from what
the sources say I did in that period, changes to my topics, and journal entries. Ratings default
to the worst rating among the item's journal entries; without any, an item that
currently needs attention is YELLOW and everything else GREEN. The draft is
meant to be edited before sending.
"""

from __future__ import annotations

import asyncio
import textwrap
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from dashboard import ai
from dashboard.config import Config
from dashboard.models import RATINGS, Activity, Item, JournalEntry, parse_time, excerpt
from dashboard.sources import bugzilla, github, jira, kernel, localgit, obs
from dashboard.store import Store

DEFAULT_HEADER = "work report - {name} - {weeks}"
# Sections in the report, most urgent first.
SECTION_ORDER = tuple(reversed(RATINGS))
ACTIVITY_SOURCES = {"bugzilla": bugzilla.activity, "jira": jira.activity, "obs": obs.activity,
                    "github": github.activity, "git": localgit.activity}


# Periods

def week_start(day: date) -> datetime:
    """Local midnight on the Monday of ``day``'s week."""
    monday = day - timedelta(days=day.weekday())
    return datetime.combine(monday, time()).astimezone()


def _iso_week(ts: datetime) -> tuple[int, int]:
    year, week, _ = ts.date().isocalendar()
    return year, week


@dataclass(frozen=True)
class Period:
    """``weeks`` consecutive weeks, the first starting at ``start`` (a local Monday midnight)."""

    start: datetime
    weeks: int = 1

    @property
    def end(self) -> datetime:
        """Exclusive end: the Monday after the last week (recomputed locally, so DST is right)."""
        return week_start(self.start.date() + timedelta(days=7 * self.weeks))

    @property
    def last_week_start(self) -> datetime:
        return week_start(self.start.date() + timedelta(days=7 * (self.weeks - 1)))

    @property
    def label(self) -> str:
        """For file names and titles: "2026-W48", "2026-W46-W48" or "2025-W52-2026-W01"."""
        (y1, w1), (y2, w2) = _iso_week(self.start), _iso_week(self.last_week_start)
        if self.weeks == 1:
            return f"{y1}-W{w1:02d}"
        return f"{y1}-W{w1:02d}-W{w2:02d}" if y1 == y2 else f"{y1}-W{w1:02d}-{y2}-W{w2:02d}"

    @property
    def week_numbers(self) -> str:
        """"48" or "46-48"."""
        w1, w2 = _iso_week(self.start)[1], _iso_week(self.last_week_start)[1]
        return str(w1) if self.weeks == 1 else f"{w1}-{w2}"


PERIOD_HELP = (
    "last = last week · this = this week · 3 = the last 3 weeks · "
    "2026-W48 = that week · 2026-W46..2026-W48 = a range"
)


def parse_period(spec: str | None, today: date | None = None) -> Period:
    """Parse a report period.

    ``None``/"last" -> last week, "this" -> this week, "3" -> the last three
    weeks (ending with last week), "2026-W48" -> that week, and
    "2026-W46..2026-W48" -> that inclusive range.
    """
    today = today or date.today()
    spec = (spec or "last").strip()
    last = week_start(today - timedelta(days=7))
    if spec.isdigit():
        weeks = int(spec)
        if weeks < 1:
            raise ValueError("A report covers at least one week")
        return Period(week_start(last.date() - timedelta(days=7 * (weeks - 1))), weeks)
    first, sep, final = spec.partition("..")
    start = _parse_week(first, today)
    if not sep:
        return Period(start)
    stop = _parse_week(final, today)
    weeks = (stop.date() - start.date()).days // 7 + 1
    if weeks < 1:
        raise ValueError(f"{spec!r} ends before it starts")
    return Period(start, weeks)


def _parse_week(spec: str, today: date) -> datetime:
    spec = spec.strip()
    if spec == "this":
        return week_start(today)
    if spec == "last":
        return week_start(today - timedelta(days=7))
    try:
        year, week = spec.upper().split("-W")
        return week_start(date.fromisocalendar(int(year), int(week), 1))
    except ValueError:
        raise ValueError(
            f"Unknown week {spec!r}; use 'last', 'this', a number of weeks, YYYY-Www or YYYY-Www..YYYY-Www"
        ) from None


def report_path(config: Config, period: Period) -> Path:
    return config.report.path / f"weekly-report-{period.label}.txt"


def utc_iso(ts: datetime) -> str:
    """Same format as Store timestamps, so they compare as strings."""
    return ts.astimezone(timezone.utc).isoformat(timespec="seconds")


# Building entries

@dataclass
class Entry:
    key: str
    ref: str
    title: str
    rating: str = "GREEN"
    activity: list[str] = field(default_factory=list)  # from the sources, merged; comments as excerpts
    actions: list[str] = field(default_factory=list)  # the same without comments (for the AI)
    comments: list[str] = field(default_factory=list)  # my comments in full (for the AI)
    notes: list[str] = field(default_factory=list)  # my journal entries
    kernel: list[str] = field(default_factory=list)  # my kernel-source commits (only for the AI)
    commits: list[str] = field(default_factory=list)  # subjects of my commits, e.g. in a git repo (only for the AI)
    ai_only: bool = False  # made from kernel-source history alone: dropped if the AI writes nothing
    description: str = ""  # written by the AI; replaces activity and notes
    first: datetime | None = None

    @property
    def lines(self) -> list[str]:
        return [self.description] if self.description else self.activity + self.notes


def _worst(ratings) -> str:
    return max(ratings, key=RATINGS.index)


def merge_texts(texts: list[str]) -> list[str]:
    """Combine activity texts for one item into report lines.

    Repeats are counted ("Commented (2x)") and texts sharing a "prefix: "
    are joined ("SR#1 submit to X: submitted, accepted").
    """
    groups: dict[str, Counter] = {}
    for text in texts:
        prefix, sep, rest = text.partition(": ")
        groups.setdefault(prefix if sep else text, Counter())[rest if sep else ""] += 1
    lines = []
    for prefix, rests in groups.items():
        parts = [r if n == 1 else f"{r} ({n}x)" for r, n in rests.items() if r]
        if parts:
            lines.append(f"{prefix}: {', '.join(parts)}")
        else:
            n = rests[""]
            lines.append(prefix if n == 1 else f"{prefix} ({n}x)")
    return lines


def build_entries(activities: list[Activity], journal: list[JournalEntry], attention: set[str]) -> list[Entry]:
    entries: dict[str, Entry] = {}
    texts: dict[str, list[str]] = {}
    ratings: dict[str, list[str]] = {}

    def entry(key: str, ref: str, title: str, when: str) -> Entry:
        e = entries.setdefault(key, Entry(key=key, ref=ref, title=title))
        ts = parse_time(when)
        if ts and (e.first is None or ts < e.first):
            e.first = ts
        return e

    said: dict[str, list[tuple[str, str]]] = {}  # comments: (Commented/Reported, text)
    for act in sorted(activities, key=lambda a: parse_time(a.when) or datetime.min.replace(tzinfo=timezone.utc)):
        e = entry(act.key, act.ref, act.title, act.when)
        e.commits += act.commits
        if act.detail:
            said.setdefault(act.key, []).append((act.text, act.detail))
            e.comments.append(act.detail)
        else:
            texts.setdefault(act.key, []).append(act.text)

    for note in sorted(journal, key=lambda j: j.ts):
        if note.item_key:
            e = entry(note.item_key, note.item_ref, note.item_title, note.ts)
            e.notes.append(note.text)
            ratings.setdefault(e.key, []).append(note.rating)
        else:
            e = entry(note.key, "", note.text, note.ts)
            ratings.setdefault(e.key, []).append(note.rating)

    for key, e in entries.items():
        e.actions = merge_texts(texts.get(key, []))
        e.activity = e.actions + [f"{what}: \"{excerpt(text)}\"" for what, text in said.get(key, [])]
        if key in ratings:
            e.rating = _worst(ratings[key])
        elif key in attention:
            e.rating = "YELLOW"

    far_future = datetime.max.replace(tzinfo=timezone.utc)
    return sorted(entries.values(), key=lambda e: (SECTION_ORDER.index(e.rating), e.first or far_future))


def render(entries: list[Entry], period: Period, header: str = DEFAULT_HEADER, name: str = "",
           width: int = 74) -> str:
    """Render in the SUSE Labs layout: a [RED]/[YELLOW]/[GREEN] section per rating, e.g.

        [GREEN]

        - [Bug 1281143] VUL-0: CVE-2026-89810: kernel: drm/amdkfd: Fix error path
          at svm_migrate_copy_to_ram
          Backported to fixes/linux-6.4 and SL-16.0.
    """
    numbers = period.week_numbers
    sunday = period.end.date() - timedelta(days=1)
    out = [
        header.format(
            name=name,
            weeks=f"week {numbers}" if period.weeks == 1 else f"weeks {numbers}",
            week=numbers,
            year=_iso_week(period.start)[0],
            start=f"{period.start:%Y-%m-%d}",
            end=f"{sunday:%Y-%m-%d}",
        ),
        "",
    ]
    if not entries:
        out.append("Nothing recorded.")
    for rating in SECTION_ORDER:
        section = [e for e in entries if e.rating == rating]
        if not section:
            continue
        out += [f"[{rating}]", ""]
        for e in section:
            head = f"- [{e.ref}] {e.title}".rstrip() if e.ref else f"- {e.title}"
            out += textwrap.wrap(head, width, subsequent_indent="  ", break_on_hyphens=False)
            for line in e.lines:
                out += textwrap.wrap(line, width, initial_indent="  ", subsequent_indent="  ",
                                     break_on_hyphens=False)
            out.append("")
    return "\n".join(out).rstrip() + "\n"


# Generation

async def collect(config: Config, store: Store, period: Period) -> tuple[list[Activity], list[JournalEntry], list[str]]:
    """Gather the period's activities from every enabled source. Returns (activities, journal, errors)."""
    start, end = period.start, period.end
    enabled = [(name, fn) for name, fn in ACTIVITY_SOURCES.items() if getattr(config, name).enabled]
    results = await asyncio.gather(
        *(fn(getattr(config, name), start, end) for name, fn in enabled), return_exceptions=True
    )
    activities = store.topic_activities(utc_iso(start), utc_iso(end)) + store.cve_activities(utc_iso(start), utc_iso(end))
    errors = []
    for (name, _), result in zip(enabled, results):
        if isinstance(result, BaseException):
            errors.append(f"{name}: {result}")
        else:
            activities += result
    return activities, store.journal(utc_iso(start), utc_iso(end)), errors


KERNEL_OTHER = "kernel:other"  # my kernel-source commits naming no bug or Jira issue


def kernel_line(c: kernel.KernelCommit) -> str:
    where = ", ".join(f"{b} ({s})" for b, s in sorted(c.branches.items()))
    return f"{c.subject.lstrip('- ')} [{where}]"


def attach_kernel(entries: list[Entry], commits: list[kernel.KernelCommit], store: Store,
                  cached: dict[str, Item]) -> list[Entry]:
    """File my kernel-source commits under the entries they reference (bsc#, jsc#, CVE), for the AI.

    Commits for items not in the report yet get new entries (marked ai_only); the rest
    (git-fixes, blacklist.conf, ...) go to one "kernel-source" entry.
    """
    by_key = {e.key: e for e in entries}

    def target(c: kernel.KernelCommit) -> tuple[str, str, str]:
        for tag in c.tags:
            if tag.startswith("bsc#"):
                bug = tag[4:]
                title = (cached.get(f"bugzilla:{bug}") or Item("", "", "")).title
                title = title or next((r["title"] for r in store.cves() if r["bug"] == bug), "")
                return f"bugzilla:{bug}", f"Bug {bug}", title
            if tag.startswith("jsc#"):
                key = tag[4:]
                return f"jira:{key}", key, (cached.get(f"jira:{key}") or Item("", "", "")).title
        for tag in c.tags:
            if tag.startswith("CVE-") and (row := store.cve(tag)) and row["bug"]:
                return f"bugzilla:{row['bug']}", f"Bug {row['bug']}", row["title"]
        return KERNEL_OTHER, "", "Kernel backports and maintenance (kernel-source)"

    for c in commits:
        key, ref, title = target(c)
        if key not in by_key:
            by_key[key] = Entry(key=key, ref=ref, title=title or c.subject, ai_only=True,
                                first=parse_time(c.date))
            entries.append(by_key[key])
        by_key[key].kernel.append(kernel_line(c))
    return sorted(entries, key=lambda e: SECTION_ORDER.index(e.rating))  # stable: new ones last in a section


def kernel_summary(entries: list[Entry], period: Period, note: str = "") -> str:
    """What the AI gets from kernel-source, per item, for the user to see."""
    head = f"kernel-source commits passed to the AI, {period.label}"
    lines = [head, "=" * len(head), ""]
    if note:
        return "\n".join(lines + [note])
    shown = [e for e in entries if e.kernel]
    if not shown:
        return "\n".join(lines + ["No commits of yours on origin in this period."])
    for e in shown:
        heading = f"[{e.ref}] {e.title}" if e.ref else e.title
        lines.append(heading + ("  (added for the AI; left out if it writes nothing)" if e.ai_only else ""))
        lines += [f"  - {k}" for k in e.kernel]
        lines.append("")
    total = sum(len(e.kernel) for e in shown)
    lines.append(f"{total} commit{'s' if total != 1 else ''} under {len(shown)} item{'s' if len(shown) != 1 else ''}.")
    return "\n".join(lines)


def cached_items(store: Store) -> dict[str, Item]:
    found: dict[str, Item] = {}
    for name in ACTIVITY_SOURCES:
        if cached := store.load_cache(name):
            found.update((i.key, i) for i in cached[1])
    return found


def attention_keys(store: Store) -> set[str]:
    keys = set()
    for name in ACTIVITY_SOURCES:
        cached = store.load_cache(name)
        if cached:
            keys.update(i.key for i in cached[1] if i.attention)
    return keys


def item_context(store: Store, entry: Entry, cached: dict[str, Item]) -> list[str]:
    """Background on an item for the AI: its current state and my notes on it."""
    context = []
    item = cached.get(entry.key)
    if item:
        state = ", ".join(p for p in (item.status, item.priority) if p)
        if state:
            context.append(f"Current state: {state}")
        context += [line.strip() for line in item.detail.splitlines() if line.strip()]
    source, _, ident = entry.key.partition(":")
    if source == "topic" and (topic := store.topic(int(ident))):
        context.append(f"Own topic, status {topic.status}")
        if topic.notes.strip():
            context.append(f"Topic notes: {' '.join(topic.notes.split())}")
    note = store.annotation(entry.key)[1]
    if note.strip():
        context.append(f"My note on this item: {' '.join(note.split())}")
    return context


async def describe_with_ai(config: Config, store: Store, entries: list[Entry],
                           progress: Callable[[int, int], None] | None = None,
                           facts: Callable[[str], None] | None = None) -> list[str]:
    """Fill in ``Entry.description`` using Ollama. Returns errors. ``facts`` gets what the model was
    given for the items (for changing the report on request later)."""
    cached = cached_items(store)
    prompts = [
        (e.ref or e.title, ai.item_prompt(e.ref, e.title, e.rating, e.actions, e.notes,
                                          item_context(store, e, cached), e.comments, e.kernel, e.commits))
        for e in entries
    ]
    if facts:
        facts("\n\n".join(prompt for _, prompt in prompts))
    descriptions, errors = await ai.write_descriptions(config.ollama, prompts, progress)
    for i, text in descriptions.items():
        entries[i].description = text
    return errors


async def generate(config: Config, store: Store, period: Period, use_ai: bool = False,
                   progress: Callable[[int, int], None] | None = None,
                   kernel_info: Callable[[str], None] | None = None,
                   facts: Callable[[str], None] | None = None) -> tuple[str, list[str]]:
    """Build the report text for ``period``. Returns (text, errors).

    With ``use_ai``, an Ollama model writes each item's description; items it
    fails on keep the plain activity lines. ``kernel_info`` gets the kernel-source
    commits passed to the AI (as text), before the AI starts.
    """
    activities, journal, errors = await collect(config, store, period)
    entries = build_entries(activities, journal, attention_keys(store))
    if use_ai:
        # My kernel-source commits help the AI say what the work was; the plain draft leaves them out.
        note = ""
        if config.kernel.enabled:
            try:
                commits = await kernel.history(config.kernel, period.start, period.end)
            except Exception as exc:  # git missing, repo gone, ...
                errors.append(f"kernel-source history: {exc}")
                note = f"Couldn't read the history, so nothing is passed: {exc}"
            else:
                entries = attach_kernel(entries, commits, store, cached_items(store))
        else:
            note = "kernel-source isn't set up ([kernel] repo and user), so nothing is passed."
        if kernel_info:
            kernel_info(kernel_summary(entries, period, note))
        errors += await describe_with_ai(config, store, entries, progress, facts)
        entries = [e for e in entries if not e.ai_only or e.description]
    return render(entries, period, config.report.header, config.report.name, config.report.width), errors

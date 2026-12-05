from __future__ import annotations

import re

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone


def parse_time(value: str) -> datetime | None:
    """Parse the timestamp formats the sources use; naive times are taken as UTC."""
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            ts = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")  # Jira: ...000+0000
        except ValueError:
            return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


@dataclass
class Item:
    """A single tracked thing from a remote source (bug, issue, package, request)."""

    source: str  # "bugzilla", "jira", "obs", "github"
    id: str
    title: str
    status: str = ""
    priority: str = ""
    url: str = ""
    updated: str = ""  # ISO 8601
    kind: str = ""  # e.g. "bug", "package", "request"
    detail: str = ""  # free-form extra info shown in the detail pane
    attention: bool = False  # needs action from me (needinfo, build failure, ...)
    extra: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.source}:{self.id}"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> Item:
        return cls(**data)


@dataclass
class Topic:
    """Something I'm working on that isn't tracked anywhere else."""

    id: int
    title: str
    status: str = "open"  # "open", "active", "done"
    notes: str = ""
    created: str = ""
    updated: str = ""

    @property
    def key(self) -> str:
        return f"topic:{self.id}"


TOPIC_STATUSES = ("open", "active", "done")
RATINGS = ("GREEN", "YELLOW", "RED")  # SUSE Labs weekly report status tags


@dataclass
class Activity:
    """Something I did on an item during the report period."""

    key: str  # item key, e.g. "bugzilla:123"; groups activities in the report
    ref: str  # how the report refers to it, e.g. "Bug 123" -> "[Bug 123]"
    title: str
    when: str  # ISO 8601
    text: str  # e.g. "Commented", "Status: NEW -> IN_PROGRESS"
    detail: str = ""  # what I wrote, for comments (cleaned up by comment_text)
    commits: list[str] = field(default_factory=list)  # commit subjects behind it: for the AI only


COMMENT_LIMIT = 3000  # characters of one comment kept for the report's AI


def comment_text(text: str, limit: int = COMMENT_LIMIT) -> str:
    """A comment as plain prose for the report: other people's quoted text (``> ...``,
    "(In reply to X from comment #3)") dropped, whitespace collapsed, very long ones cut."""
    lines = [line for line in text.splitlines()
             if not line.lstrip().startswith(">") and not re.match(r"\s*\(In reply to .*\)\s*$", line)]
    flat = " ".join(" ".join(lines).split())
    return flat if len(flat) <= limit else flat[:limit].rsplit(" ", 1)[0] + " […]"


def excerpt(text: str, limit: int = 160) -> str:
    """The start of a comment, cut at a word, for the plain report."""
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0].rstrip(",.;:") + "…"


@dataclass
class JournalEntry:
    """A manual "what I did" note, optionally attached to an item or topic."""

    id: int
    ts: str
    text: str
    rating: str = "GREEN"
    item_key: str = ""
    # Snapshot of how the item was referred to, so the report doesn't depend
    # on the item still being in the cache.
    item_ref: str = ""
    item_title: str = ""

    @property
    def key(self) -> str:
        return f"journal:{self.id}"


def package_label(project: str, package: str) -> tuple[str, str]:
    return f"Package {project}/{package}", ""


def report_label(item: Item | Topic) -> tuple[str, str]:
    """(ref, title) used for an item in the weekly report; sources' activities use the same."""
    if isinstance(item, Topic):
        return "", item.title
    if item.source == "bugzilla":
        return f"Bug {item.id}", item.title
    if item.source == "git":
        return item.title, ""  # the repository's directory name, as in its activities
    if item.source == "obs" and item.kind == "package":
        return package_label(*item.id.split("/", 1))
    return item.id, item.title

from __future__ import annotations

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

    source: str  # "bugzilla", "jira", "obs"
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
    if item.source == "obs" and item.kind == "package":
        return package_label(*item.id.split("/", 1))
    return item.id, item.title

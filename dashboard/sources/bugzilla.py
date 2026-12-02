"""Bugzilla 5 REST API: bugs assigned to me, plus bugs with needinfo requests for me."""

from __future__ import annotations

import re
from datetime import datetime, timezone

import httpx

from dashboard.config import BugzillaConfig
from dashboard.models import Activity, Item, parse_time, comment_text
from dashboard.sources import SourceError, get_with_retry

FIELDS = "id,alias,summary,status,resolution,priority,severity,product,component,last_change_time,flags,assigned_to,deadline"
CVE_RE = re.compile(r"\bCVE-\d{4}-\d{4,}\b")


def bug_cves(bug: dict) -> list[str]:
    """CVE ids of a bug: security bugs carry them as alias and in "VUL-0: CVE-…" summaries."""
    found = CVE_RE.findall(" ".join(bug.get("alias") or []) + " " + bug.get("summary", ""))
    return list(dict.fromkeys(found))


def parse_bugs(data: dict, web_url: str, email: str = "") -> list[Item]:
    items = []
    for bug in data.get("bugs", []):
        needinfo = [
            f
            for f in bug.get("flags", [])
            if f.get("name") == "needinfo" and f.get("status") == "?" and f.get("requestee") == email
        ]
        status = bug.get("status", "")
        if bug.get("resolution"):
            status += f"/{bug['resolution']}"
        detail = f"{bug.get('product', '')} / {bug.get('component', '')}"
        if bug.get("severity"):
            detail += f"\nSeverity: {bug['severity']}"
        for flag in needinfo:
            detail += f"\nNEEDINFO requested by {flag.get('setter', '?')}"
        items.append(
            Item(
                source="bugzilla",
                id=str(bug["id"]),
                title=bug.get("summary", ""),
                status=status,
                # "P2 - High" -> "P2"
                priority=bug.get("priority", "").split(" ")[0],
                url=f"{web_url.rstrip('/')}/show_bug.cgi?id={bug['id']}",
                updated=bug.get("last_change_time", ""),
                kind="bug",
                detail=detail,
                attention=bool(needinfo),
                extra={"needinfo": bool(needinfo), "cves": bug_cves(bug), "deadline": bug.get("deadline") or "",
                       # bugs with a needinfo for me are listed too; only assigned ones are mine
                       "assigned": not email or bug.get("assigned_to") in (None, email)},
            )
        )
    return items


async def fetch(cfg: BugzillaConfig) -> list[Item]:
    # SUSE's Bugzilla silently ignores the X-BUGZILLA-API-KEY header and answers
    # anonymously (hiding private bugs), so the key has to go in the query string.
    headers = {"Accept": "application/json"}
    queries = [{"assigned_to": cfg.email, "resolution": "---"}]
    if cfg.include_needinfo:
        queries.append(
            {
                "f1": "requestees.login_name",
                "o1": "equals",
                "v1": cfg.email,
                "f2": "flagtypes.name",
                "o2": "equals",
                "v2": "needinfo",
            }
        )
    items: dict[str, Item] = {}
    async with httpx.AsyncClient(base_url=cfg.url, headers=headers, timeout=60) as client:
        for params in queries:
            resp = await get_with_retry(client, "/rest/bug",
                                        params={**params, "include_fields": FIELDS, "api_key": cfg.api_key})
            data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            if resp.is_error or data.get("error"):
                raise SourceError(f"Bugzilla: {data.get('message') or resp.status_code}")
            for item in parse_bugs(data, cfg.web_url, cfg.email):
                # The needinfo query result carries the same data, so merging is safe.
                items[item.id] = item
    return sorted(items.values(), key=lambda i: i.updated, reverse=True)


# Weekly activity

BATCH = 50
# Fields whose changes are noise in a status report.
IGNORED_FIELDS = {"cc", "whiteboard", "see_also", "keywords", "bug_group", "deadline"}


def history_activities(bug: dict, history: list[dict], email: str, start: datetime, end: datetime) -> list[Activity]:
    ref, title, key = f"Bug {bug['id']}", bug.get("summary", ""), f"bugzilla:{bug['id']}"
    out = []
    for entry in history:
        when = parse_time(entry.get("when", ""))
        if entry.get("who") != email or not when or not start <= when < end:
            continue
        for change in entry.get("changes", []):
            field, removed, added = change.get("field_name"), change.get("removed", ""), change.get("added", "")
            if field == "status":
                text = f"Status: {removed} -> {added}"
            elif field == "resolution" and added:
                text = f"Resolved {added}"
            elif field == "assigned_to" and added == email:
                text = "Took the bug"
            elif field == "assigned_to":
                text = f"Reassigned to {added}"
            elif field == "flagtypes.name" and f"needinfo?({email})" in removed:
                text = "Answered needinfo"
            elif field == "flagtypes.name" and "needinfo?(" in added:
                text = "Requested info: " + ", ".join(
                    f.strip() for f in added.split(",") if f.strip().startswith("needinfo?")
                )
            elif field in IGNORED_FIELDS or field == "flagtypes.name":
                continue
            else:
                text = f"Changed {field}"
            out.append(Activity(key=key, ref=ref, title=title, when=entry["when"], text=text))
    return out


def comment_activities(bug: dict, comments: list[dict], email: str, start: datetime, end: datetime) -> list[Activity]:
    out = []
    for comment in comments:
        when = parse_time(comment.get("time", ""))
        if comment.get("creator") != email or not when or not start <= when < end:
            continue
        out.append(Activity(
            key=f"bugzilla:{bug['id']}", ref=f"Bug {bug['id']}", title=bug.get("summary", ""),
            when=comment["time"], text="Reported" if comment.get("count") == 0 else "Commented",
            detail=comment_text(comment.get("text") or ""),  # private comments too: the report is internal
        ))
    return out


async def activity(cfg: BugzillaConfig, start: datetime, end: datetime) -> list[Activity]:
    since = start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    auth = {"api_key": cfg.api_key}
    # Bugs changed since the start of the week that I'm involved in. Each is
    # then checked in detail for changes and comments by me.
    queries = [
        {"f1": "commenter", "o1": "equals", "v1": cfg.email},
        {"assigned_to": cfg.email},
        {"reporter": cfg.email},
    ]
    async with httpx.AsyncClient(base_url=cfg.url, headers={"Accept": "application/json"}, timeout=60) as client:

        async def get(path: str, params) -> dict:
            # The server rate-limits (HTTP 429): requests are sequential and back off.
            resp = await get_with_retry(client, path, attempts=5, params=params)
            data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            if resp.is_error or data.get("error"):
                raise SourceError(f"Bugzilla: {data.get('message') or resp.status_code}")
            return data

        bugs: dict[int, dict] = {}
        for q in queries:
            data = await get("/rest/bug", {**q, "last_change_time": since, "include_fields": "id,summary", **auth})
            bugs.update((b["id"], b) for b in data.get("bugs", []))

        activities: list[Activity] = []
        ids = sorted(bugs)
        for i in range(0, len(ids), BATCH):
            # History and comments accept extra bug ids, so one call covers a whole batch.
            first, *rest = ids[i:i + BATCH]
            params = [("new_since", since), ("api_key", cfg.api_key), *(("ids", str(r)) for r in rest)]
            history = await get(f"/rest/bug/{first}/history", params)
            comments = await get(f"/rest/bug/{first}/comment", params)
            # Comments first: an answer to a needinfo is a comment plus a flag change.
            for bug_id, entry in comments.get("bugs", {}).items():
                activities += comment_activities(bugs[int(bug_id)], entry.get("comments", []), cfg.email, start, end)
            for entry in history.get("bugs", []):
                activities += history_activities(bugs[entry["id"]], entry.get("history", []), cfg.email, start, end)
    return activities


async def summaries(cfg: BugzillaConfig, ids: list[int]) -> dict[int, str]:
    """Bug summaries by id. Bugs that can't be seen are left out."""
    out: dict[int, str] = {}
    async with httpx.AsyncClient(base_url=cfg.url, headers={"Accept": "application/json"}, timeout=60) as client:
        for i in range(0, len(ids), BATCH):
            # permissive: skip bugs I may not see instead of failing the whole batch.
            params = [("api_key", cfg.api_key), ("include_fields", "id,summary"), ("permissive", "1"),
                      *(("id", str(b)) for b in ids[i:i + BATCH])]
            resp = await get_with_retry(client, "/rest/bug", params=params)
            data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            if resp.is_error or data.get("error"):
                raise SourceError(f"Bugzilla: {data.get('message') or resp.status_code}")
            out.update((b["id"], b.get("summary", "")) for b in data.get("bugs", []))
    return out

"""Jira Data Center REST API v2, authenticated with a personal access token."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

import httpx

from dashboard.config import JiraConfig
from dashboard.models import Activity, Item, comment_text, parse_time
from dashboard.sources import SourceError, get_with_retry

FIELDS = "summary,status,priority,updated,issuetype,project,reporter"


def _name(fields: dict, key: str) -> str:
    value = fields.get(key) or {}
    return value.get("name") or value.get("displayName", "")


def parse_issues(data: dict, base_url: str) -> list[Item]:
    items = []
    for issue in data.get("issues", []):
        f = issue.get("fields", {})
        name = lambda key: _name(f, key)  # noqa: E731
        items.append(
            Item(
                source="jira",
                id=issue["key"],
                title=f.get("summary", ""),
                status=name("status"),
                priority=name("priority"),
                url=f"{base_url.rstrip('/')}/browse/{issue['key']}",
                updated=f.get("updated", ""),
                kind=name("issuetype").lower(),
                detail=f"Project: {name('project')}\nType: {name('issuetype')}\nReporter: {name('reporter')}",
            )
        )
    return items


def _client(cfg: JiraConfig) -> httpx.AsyncClient:
    headers = {"Authorization": f"Bearer {cfg.token}", "Accept": "application/json"}
    return httpx.AsyncClient(base_url=cfg.url, headers=headers, timeout=60)


def _check(resp: httpx.Response) -> None:
    if resp.status_code == 401:
        raise SourceError("Jira: authentication failed, check the token")
    if resp.is_error:
        try:
            msg = "; ".join(resp.json().get("errorMessages", [])) or resp.status_code
        except ValueError:
            msg = resp.status_code
        raise SourceError(f"Jira: {msg}")


async def fetch(cfg: JiraConfig) -> list[Item]:
    params = {"jql": cfg.jql, "fields": FIELDS, "maxResults": 200}
    async with _client(cfg) as client:
        resp = await get_with_retry(client, "/rest/api/2/search", params=params)
    _check(resp)
    return parse_issues(resp.json(), cfg.url)


# Weekly activity

def plain_text(markup: str) -> str:
    """Jira wiki markup as plain text: quotes of others dropped, long code/log blocks
    replaced by a marker, mentions and links reduced to their text."""
    text = re.sub(r"\{quote\}.*?\{quote\}", " ", markup, flags=re.S)
    text = re.sub(r"^bq\. .*$", " ", text, flags=re.M)

    def block(m: re.Match) -> str:
        body = m.group(2).strip()
        return body if len(body) <= 300 else f"[{len(body.splitlines())} lines of code/log]"

    text = re.sub(r"\{(code|noformat)(?::[^}]*)?\}(.*?)\{\1\}", block, text, flags=re.S)
    text = re.sub(r"\[~([^\]]+)\]", r"@\1", text)  # [~user]
    text = re.sub(r"\[([^\]|]+)\|[^\]]+\]", r"\1", text)  # [text|url]
    text = re.sub(r"\{color(?::[^}]*)?\}", "", text)
    text = re.sub(r"^h[1-6]\. ", "", text, flags=re.M)
    return comment_text(text)


def issue_activities(issue: dict, me: str, start: datetime, end: datetime) -> list[Activity]:
    """Comments, field changes and creation by user ``me`` within [start, end)."""
    f = issue.get("fields", {})
    base = dict(key=f"jira:{issue['key']}", ref=issue["key"], title=f.get("summary", ""))

    def in_range(ts: str) -> bool:
        t = parse_time(ts)
        return t is not None and start <= t < end

    out = []
    if (f.get("reporter") or {}).get("name") == me and in_range(f.get("created", "")):
        out.append(Activity(**base, when=f["created"], text="Created"))
    for comment in (f.get("comment") or {}).get("comments", []):
        if (comment.get("author") or {}).get("name") == me and in_range(comment.get("created", "")):
            out.append(Activity(**base, when=comment["created"], text="Commented",
                                detail=plain_text(comment.get("body") or "")))
    for history in (issue.get("changelog") or {}).get("histories", []):
        if (history.get("author") or {}).get("name") != me or not in_range(history.get("created", "")):
            continue
        for item in history.get("items", []):
            field = item.get("field", "")
            if field == "status":
                text = f"Status: {item.get('fromString')} -> {item.get('toString')}"
            elif field == "resolution" and item.get("toString"):
                text = f"Resolved {item['toString']}"
            elif field == "assignee":
                text = f"Assigned to {item.get('toString') or 'nobody'}"
            elif field in ("description", "summary", "Sprint", "Link", "labels", "Fix Version"):
                text = f"Updated {field.lower()}"
            else:
                continue
            out.append(Activity(**base, when=history["created"], text=text))
    return out


async def activity(cfg: JiraConfig, start: datetime, end: datetime) -> list[Activity]:
    # Pad the JQL date filter by a day: JQL dates are in the server's timezone.
    since = (start - timedelta(days=1)).strftime("%Y-%m-%d")
    jql = (
        "(assignee = currentUser() OR reporter = currentUser() OR watcher = currentUser()) "
        f'AND updated >= "{since}" ORDER BY updated DESC'
    )
    params = {"jql": jql, "fields": "summary,comment,created,reporter", "expand": "changelog", "maxResults": 200}
    async with _client(cfg) as client:
        me_resp = await get_with_retry(client, "/rest/api/2/myself")
        _check(me_resp)
        resp = await get_with_retry(client, "/rest/api/2/search", params=params)
        _check(resp)
    me = me_resp.json().get("name", "")
    return [a for issue in resp.json().get("issues", []) for a in issue_activities(issue, me, start, end)]

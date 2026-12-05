"""GitHub, through the gh CLI: one stored gh login per configured account.

The tab lists open issues and pull requests that involve an account (author, assignee,
mentioned, commented) or ask for its review, plus unread notifications. Private
repositories are left out everywhere.

The weekly report's activity comes from three places, since none has it all:

- the account's events (comments, reviews, opened/closed/merged; the last 90 days),
- contributionsCollection: commits per repository (default branch), with their headlines,
- a lookup of titles: pull request events no longer carry one.

Only repositories listed in ``report_repos`` go into the report.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import re
import shutil
from datetime import datetime, timezone

from dashboard.config import GitHubConfig
from dashboard.models import Activity, Item, comment_text, parse_time
from dashboard.sources import SourceError, kill_tree

HOST = "github.com"
TIMEOUT = 60
EVENT_PAGES = 3  # GitHub keeps 300 events (100 a page), at most 90 days
# Unread notifications that ask something of me.
ATTENTION_REASONS = {"review_requested", "mention", "team_mention", "assign", "ci_activity", "approval_requested"}
REASONS = {"review_requested": "review requested", "mention": "mentioned", "team_mention": "team mentioned",
           "assign": "assigned", "ci_activity": "CI", "approval_requested": "approval requested",
           "author": "yours", "comment": "commented", "subscribed": "watching", "state_change": "state changed",
           "manual": "subscribed", "security_alert": "security alert", "invitation": "invitation"}

_tokens: dict[str, str] = {}


# gh

async def _gh(args: list[str], token: str = "", stdin: bytes | None = None, timeout: float = TIMEOUT) -> tuple[int, str, str]:
    if not shutil.which("gh"):
        raise SourceError("GitHub: gh is not installed")
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1", "GH_NO_UPDATE_NOTIFIER": "1"}
    if token:
        env["GH_TOKEN"] = token
    proc = await asyncio.create_subprocess_exec(
        "gh", *args, env=env, stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        kill_tree(proc)
        if isinstance(exc, asyncio.CancelledError):
            raise
        return 124, "", f"gh {args[0]} timed out"
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")


def _error(err: str, code: int) -> str:
    text = " ".join(err.split())
    return text[-300:] if text else f"exit {code}"


async def token(account: str) -> str:
    """The account's token from gh's store (`gh auth login`, once per account)."""
    if account not in _tokens:
        code, out, err = await _gh(["auth", "token", "--hostname", HOST, "--user", account])
        if code != 0 or not out.strip():
            raise SourceError(f"GitHub: {account} isn't logged in to gh; run `gh auth login` and log in as "
                              f"{account}")
        _tokens[account] = out.strip()
    return _tokens[account]


def forget_tokens() -> None:
    _tokens.clear()


async def api(account: str, path: str, paginate: bool = False):
    """GET a REST path as ``account``; with ``paginate`` the pages' lists joined."""
    args = ["api", path, "-H", "Accept: application/vnd.github+json"]
    if paginate:
        args += ["--paginate", "--slurp"]
    code, out, err = await _gh(args, await token(account))
    if code != 0:
        if "401" in err or "Bad credentials" in err:
            _tokens.pop(account, None)
            raise SourceError(f"GitHub: gh's login for {account} was rejected; run `gh auth login` again")
        raise SourceError(f"GitHub ({account}): {path.split('?')[0]}: {_error(err, code)}")
    data = json.loads(out or "null")
    if paginate:
        return [x for page in data or [] for x in page]
    return data


async def graphql(account: str, query: str, variables: dict | None = None) -> dict:
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    code, out, err = await _gh(["api", "graphql", "--input", "-"], await token(account), stdin=body)
    try:
        data = json.loads(out or "{}")
    except ValueError:
        data = {}
    if code != 0 and not data.get("data"):
        messages = "; ".join(e.get("message", "") for e in data.get("errors", [])) or _error(err, code)
        raise SourceError(f"GitHub ({account}): {messages}")
    return data.get("data") or {}


# The tab

_FIELDS = """
  __typename
  ... on Issue { number title url state updatedAt repository { nameWithOwner isPrivate }
                 author { login } assignees(first: 10) { nodes { login } } labels(first: 10) { nodes { name } } }
  ... on PullRequest { number title url state isDraft updatedAt repository { nameWithOwner isPrivate }
                       author { login } assignees(first: 10) { nodes { login } } labels(first: 10) { nodes { name } }
                       reviewDecision reviewRequests(first: 20) { nodes { requestedReviewer { ... on User { login } } } }
                       commits(last: 1) { nodes { commit { statusCheckRollup { state } } } } }
"""
SEARCH = f"""
query($involves: String!, $review: String!) {{
  involves: search(query: $involves, type: ISSUE, first: 100) {{ nodes {{ {_FIELDS} }} }}
  review: search(query: $review, type: ISSUE, first: 50) {{ nodes {{ {_FIELDS} }} }}
}}
"""


def _logins(nodes) -> list[str]:
    return [n["login"] for n in nodes or [] if n and n.get("login")]


def parse_node(node: dict, account: str) -> Item | None:
    """An issue or pull request from the search; None for private repositories."""
    repo = node.get("repository") or {}
    if not node.get("number") or repo.get("isPrivate", True):
        return None
    name = repo["nameWithOwner"]
    is_pr = node.get("__typename") == "PullRequest"
    author = (node.get("author") or {}).get("login", "")
    assignees = _logins((node.get("assignees") or {}).get("nodes"))
    labels = [n["name"] for n in (node.get("labels") or {}).get("nodes") or [] if n]
    reviewers = _logins(((n or {}).get("requestedReviewer") for n in (node.get("reviewRequests") or {}).get("nodes") or []))
    checks = ""
    commits = (node.get("commits") or {}).get("nodes") or []
    if commits:
        checks = ((commits[0].get("commit") or {}).get("statusCheckRollup") or {}).get("state", "") or ""
    mine = author.lower() == account.lower()
    status, attention = "open", False
    if is_pr:
        decision = node.get("reviewDecision") or ""
        if account.lower() in (r.lower() for r in reviewers):
            status, attention = "review requested", True
        elif mine and checks in ("FAILURE", "ERROR"):
            status, attention = "checks failing", True
        elif mine and decision == "CHANGES_REQUESTED":
            status, attention = "changes requested", True
        elif node.get("isDraft"):
            status = "draft"
        elif decision == "APPROVED":
            status = "approved"
        elif decision == "REVIEW_REQUIRED":
            status = "in review"
    elif account.lower() in (a.lower() for a in assignees):
        status = "assigned"
    detail = [f"Repository: {name}", f"{'Pull request' if is_pr else 'Issue'} by {author or '?'}"]
    if assignees:
        detail.append(f"Assigned: {', '.join(assignees)}")
    if reviewers:
        detail.append(f"Review requested from: {', '.join(reviewers)}")
    if is_pr and checks:
        detail.append(f"Checks: {checks.lower()}")
    if labels:
        detail.append(f"Labels: {', '.join(labels)}")
    return Item(source="github", id=f"{name}#{node['number']}", title=node.get("title", ""), status=status,
                priority="PR" if is_pr else "Issue", url=node.get("url", ""), updated=node.get("updatedAt", ""),
                kind="pr" if is_pr else "issue", detail="\n".join(detail), attention=attention,
                extra={"repo": name, "accounts": [account], "reasons": []})


def html_url(api_url: str, repo_url: str) -> tuple[str, str]:
    """(web URL, number) of a notification's subject; the repository's page when it has no number."""
    m = re.match(r"https://api\.github\.com/repos/([^/]+/[^/]+)/(issues|pulls|commits|releases)/([^/]+)$", api_url or "")
    if not m:
        return repo_url, ""
    repo, kind, ident = m.groups()
    if kind in ("issues", "pulls"):
        return f"https://github.com/{repo}/{'pull' if kind == 'pulls' else 'issues'}/{ident}", ident
    if kind == "commits":
        return f"https://github.com/{repo}/commit/{ident}", ""
    return f"https://github.com/{repo}/releases", ""


def parse_notification(n: dict, account: str) -> Item | None:
    repo = n.get("repository") or {}
    if repo.get("private", True):
        return None
    name = repo.get("full_name", "")
    subject = n.get("subject") or {}
    url, number = html_url(subject.get("url", ""), repo.get("html_url", f"https://github.com/{name}"))
    reason = n.get("reason", "")
    kind = subject.get("type", "")
    ident = f"{name}#{number}" if number else f"{name} {kind} {n.get('id', '')}"
    label = {"PullRequest": "PR", "Issue": "Issue", "CheckSuite": "CI", "Release": "Release",
             "Discussion": "Discussion", "Commit": "Commit"}.get(kind, kind)
    return Item(source="github", id=ident, title=subject.get("title", ""), status=REASONS.get(reason, reason),
                priority=label, url=url, updated=n.get("updated_at", ""), kind="notification",
                detail=f"Repository: {name}\nNotification ({REASONS.get(reason, reason)})",
                attention=reason in ATTENTION_REASONS,
                extra={"repo": name, "accounts": [account], "reasons": [reason], "unread": True})


def merge(items: list[Item]) -> list[Item]:
    """One item per issue/PR: the search result, with the notification's reason (and attention) added."""
    out: dict[str, Item] = {}
    for item in items:
        have = out.get(item.key)
        if not have:
            out[item.key] = item
            continue
        if have.kind == "notification" and item.kind != "notification":
            have, item = item, have
            out[item.key] = have
        for account in item.extra["accounts"]:
            if account not in have.extra["accounts"]:
                have.extra["accounts"].append(account)
        for reason in item.extra["reasons"]:
            if reason not in have.extra["reasons"]:
                have.extra["reasons"].append(reason)
        if item.kind == "notification":
            have.extra["unread"] = True
            if item.attention and not have.attention:
                have.attention = True
                have.status = item.status
        have.updated = max(have.updated, item.updated)
    for item in out.values():
        if item.extra["reasons"] and item.kind != "notification":
            item.detail += "\nUnread notification: " + ", ".join(REASONS.get(r, r) for r in item.extra["reasons"])
        item.detail += f"\nAccount: {', '.join(item.extra['accounts'])}"
    return list(out.values())


async def fetch_account(cfg: GitHubConfig, account: str) -> list[Item]:
    variables = {"involves": f"involves:{account} is:open archived:false sort:updated-desc",
                 "review": f"review-requested:{account} is:open archived:false sort:updated-desc"}
    data = await graphql(account, SEARCH, variables)
    nodes = (data.get("involves") or {}).get("nodes", []) + (data.get("review") or {}).get("nodes", [])
    items = [i for n in nodes if n and (i := parse_node(n, account))]
    if cfg.notifications:
        for n in await api(account, "/notifications?per_page=50", paginate=True):
            if item := parse_notification(n, account):
                items.append(item)
    return items


async def fetch(cfg: GitHubConfig) -> list[Item]:
    results = await asyncio.gather(*(fetch_account(cfg, a) for a in cfg.accounts), return_exceptions=True)
    items, errors = [], []
    for result in results:
        if isinstance(result, BaseException):
            if not isinstance(result, SourceError):
                raise result
            errors.append(str(result))
        else:
            items += result
    if errors and not items:
        raise SourceError("; ".join(errors))
    merged = merge(items)
    merged.sort(key=lambda i: i.updated, reverse=True)
    merged.sort(key=lambda i: not i.attention)
    if errors:  # some accounts worked: show what there is, and say what didn't
        raise PartialResult(merged, "; ".join(errors))
    return merged


class PartialResult(SourceError):
    """Some accounts failed; ``items`` has the others' results."""

    def __init__(self, items: list[Item], message: str):
        super().__init__(message)
        self.items = items


# The work report

def in_report(cfg: GitHubConfig, repo: str) -> bool:
    """Is ``repo`` (owner/name) one of report_repos? Entries: owner/name, owner/* (or owner), wildcards."""
    repo = repo.lower()
    for pattern in cfg.report_repos:
        pattern = pattern.strip().lower()
        if "/" not in pattern:
            pattern += "/*"
        if fnmatch.fnmatchcase(repo, pattern):
            return True
    return False


def listed_exactly(cfg: GitHubConfig, repo: str) -> bool:
    return any(p.strip().lower() == repo.lower() for p in cfg.report_repos)


REVIEW_TEXT = {"approved": "Approved", "changes_requested": "Requested changes", "commented": "Reviewed",
               "dismissed": "Review dismissed"}


def event_activities(events: list[dict], keep, start: datetime, end: datetime) -> tuple[list[Activity], set]:
    """Activities from an account's events; also the (repo, number) pairs whose titles are missing."""
    out, untitled = [], set()
    for e in events:
        when = e.get("created_at", "")
        ts = parse_time(when)
        repo = (e.get("repo") or {}).get("name", "")
        if not e.get("public") or not ts or not (start <= ts < end) or not keep(repo):
            continue
        p = e.get("payload") or {}
        kind, action = e.get("type", ""), p.get("action", "")
        number, title, text, detail = 0, "", "", ""
        if kind == "IssueCommentEvent" and action == "created":
            issue = p.get("issue") or {}
            number, title, text = issue.get("number", 0), issue.get("title", ""), "Commented"
            detail = comment_text((p.get("comment") or {}).get("body") or "")
        elif kind == "IssuesEvent" and action in ("opened", "closed", "reopened"):
            issue = p.get("issue") or {}
            number, title = issue.get("number", 0), issue.get("title", "")
            text = {"opened": "Opened the issue", "closed": "Closed", "reopened": "Reopened"}[action]
            if action == "opened":
                detail = comment_text(issue.get("body") or "")
                text = "Opened the issue" if not detail else "Reported"
        elif kind == "PullRequestEvent" and action in ("opened", "closed", "reopened", "merged"):
            pr = p.get("pull_request") or {}
            number, title = p.get("number") or pr.get("number", 0), pr.get("title", "")
            if action == "closed" and pr.get("merged"):
                action = "merged"
            text = {"opened": "Opened the pull request", "closed": "Closed", "reopened": "Reopened",
                    "merged": "Merged"}[action]
        elif kind == "PullRequestReviewEvent":
            review, pr = p.get("review") or {}, p.get("pull_request") or {}
            number, title = pr.get("number", 0), pr.get("title", "")
            text = REVIEW_TEXT.get((review.get("state") or "").lower(), "Reviewed")
            detail = comment_text(review.get("body") or "")
        elif kind == "PullRequestReviewCommentEvent" and action == "created":
            pr = p.get("pull_request") or {}
            number, title, text = pr.get("number", 0), pr.get("title", ""), "Review comments"
        elif kind == "ReleaseEvent" and action == "published":
            release = p.get("release") or {}
            text = f"Released {release.get('tag_name') or release.get('name') or ''}".strip()
        elif kind == "CreateEvent" and p.get("ref_type") == "repository":
            text = "Created the repository"
        if not text:
            continue
        if number:
            if not title:
                untitled.add((repo, number))
            out.append(Activity(key=f"github:{repo}#{number}", ref=f"{repo}#{number}", title=title, when=when,
                                text=text, detail=detail))
        else:
            out.append(Activity(key=f"github:{repo}", ref=repo, title="", when=when, text=text))
    return out, untitled


CONTRIBUTIONS = """
query($login: String!, $from: DateTime!, $to: DateTime!) {
  user(login: $login) {
    id
    contributionsCollection(from: $from, to: $to) {
      commitContributionsByRepository(maxRepositories: 50) {
        repository { nameWithOwner isPrivate description }
        contributions { totalCount }
      }
    }
  }
}
"""


def _gql_string(text: str) -> str:
    return json.dumps(text)


def lookup_query(numbers: set[tuple[str, int]], repos: set[str], commits_since: str = "", commits_until: str = "",
                 author_id: str = "") -> tuple[str, dict]:
    """One query for titles of issues/PRs, descriptions of repos, and (with author_id) commit headlines."""
    by_repo: dict[str, set[int]] = {}
    for repo, number in numbers:
        by_repo.setdefault(repo, set()).add(number)
    for repo in repos:
        by_repo.setdefault(repo, set())
    parts, names = [], {}
    for i, (repo, nums) in enumerate(sorted(by_repo.items())):
        owner, _, name = repo.partition("/")
        alias = f"r{i}"
        names[alias] = repo
        fields = ["description"]
        fields += [f"n{n}: issueOrPullRequest(number: {n}) {{ ... on Issue {{ title }} ... on PullRequest {{ title }} }}"
                   for n in sorted(nums)]
        if author_id and repo in repos:
            fields.append(
                "defaultBranchRef { target { ... on Commit { history(first: 50, "
                f"since: {_gql_string(commits_since)}, until: {_gql_string(commits_until)}, "
                f"author: {{ id: {_gql_string(author_id)} }}) {{ nodes {{ messageHeadline committedDate }} }} }} }} }}")
        parts.append(f"{alias}: repository(owner: {_gql_string(owner)}, name: {_gql_string(name)}) {{ {' '.join(fields)} }}")
    return "query { " + " ".join(parts) + " }", names


def commit_text(count: int, headlines: list[str], shown: int = 5) -> str:
    head = f"{count} commit{'s' if count != 1 else ''}"
    if not headlines:
        return head
    listed = "; ".join(headlines[:shown]) + (f"; and {len(headlines) - shown} more" if len(headlines) > shown else "")
    return f"{head}: {listed}"


async def account_activity(cfg: GitHubConfig, account: str, start: datetime, end: datetime) -> list[Activity]:
    keep = lambda repo: in_report(cfg, repo)  # noqa: E731
    events = []
    for page in range(1, EVENT_PAGES + 1):
        batch = await api(account, f"/users/{account}/events?per_page=100&page={page}")
        events += batch or []
        oldest = parse_time((batch or [{}])[-1].get("created_at", "")) if batch else None
        if not batch or len(batch) < 100 or (oldest and oldest < start):
            break
    activities, untitled = event_activities(events, keep, start, end)

    iso = lambda t: t.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")  # noqa: E731
    data = await graphql(account, CONTRIBUTIONS, {"login": account, "from": iso(start), "to": iso(end)})
    user = data.get("user") or {}
    counts = {}
    descriptions = {}
    for c in ((user.get("contributionsCollection") or {}).get("commitContributionsByRepository") or []):
        repo = c.get("repository") or {}
        name = repo.get("nameWithOwner", "")
        if name and not repo.get("isPrivate", True) and keep(name):
            counts[name] = (c.get("contributions") or {}).get("totalCount", 0)
            descriptions[name] = repo.get("description") or ""

    repo_level = {a.ref for a in activities if "#" not in a.ref} | set(counts)
    titles, headlines = {}, {}
    if untitled or repo_level:
        query, names = lookup_query(untitled, repo_level, iso(start), iso(end), user.get("id", ""))
        found = await graphql(account, query)
        for alias, repo in names.items():
            node = found.get(alias) or {}
            descriptions.setdefault(repo, node.get("description") or "")
            for key, value in node.items():
                if key.startswith("n") and key[1:].isdigit() and value:
                    titles[(repo, int(key[1:]))] = value.get("title", "")
            history = ((((node.get("defaultBranchRef") or {}).get("target") or {}).get("history") or {})
                       .get("nodes") or [])
            headlines[repo] = [h["messageHeadline"] for h in reversed(history) if h.get("messageHeadline")]

    for a in activities:
        repo, _, number = a.ref.partition("#")
        if number and not a.title:
            a.title = titles.get((repo, int(number)), "")
        elif not number:
            a.title = descriptions.get(repo, "")
    for repo, count in counts.items():
        activities.append(Activity(key=f"github:{repo}", ref=repo, title=descriptions.get(repo, ""),
                                   when=iso(end - (end - start) / 2), text=commit_text(count, headlines.get(repo, []))))
    return activities


async def activity(cfg: GitHubConfig, start: datetime, end: datetime) -> list[Activity]:
    """What the accounts did in [start, end), in the repositories chosen for the report."""
    if not cfg.report_repos:
        return []
    results = await asyncio.gather(*(account_activity(cfg, a, start, end) for a in cfg.accounts))
    return [a for result in results for a in result]


# Settings test

async def test(cfg: GitHubConfig) -> str:
    if not cfg.accounts:
        raise SourceError("No accounts set")
    forget_tokens()
    lines, failed = [], False
    for account in cfg.accounts:
        try:
            me = await api(account, "/user")
            limit = await api(account, "/rate_limit")
        except SourceError as exc:
            lines.append(str(exc).removeprefix("GitHub: "))
            failed = True
            continue
        if (me.get("login") or "").lower() != account.lower():
            lines.append(f"{account}: gh's token for it belongs to {me.get('login')}")
            failed = True
            continue
        core = (limit.get("resources") or {}).get("core") or {}
        lines.append(f"{account}: logged in ({core.get('remaining', '?')}/{core.get('limit', '?')} requests left)")
    if failed:
        raise SourceError("; ".join(lines))
    return "; ".join(lines)

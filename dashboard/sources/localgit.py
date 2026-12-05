"""Local git repositories, listed by path in the config ([git] repos).

The tab shows each repository's branch, uncommitted changes and commits not pushed (or not pulled)
yet. The report gets my commits in the period, on any branch, matched by author email: the
repository's own user.email, plus any configured emails.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path

from dashboard.config import GitConfig
from dashboard.models import Activity, Item, parse_time
from dashboard.sources import SourceError, kill_tree

TIMEOUT = 60
SUBJECTS = 60  # commit subjects per repository passed to the report's AI


async def git(repo: Path, *args: str, timeout: float = TIMEOUT) -> tuple[int, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}  # status mustn't lock the index
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", str(repo), *args, env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, start_new_session=True)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        kill_tree(proc)
        if isinstance(exc, asyncio.CancelledError):
            raise
        return 124, f"git {args[0]} timed out"
    return proc.returncode, out.decode(errors="replace")


def display(path: Path) -> str:
    """~/src/x for paths under the home directory."""
    home = Path.home()
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) and path != home else str(path)


def paths(cfg: GitConfig) -> list[Path]:
    seen, out = set(), []
    for entry in cfg.repos:
        path = Path(entry).expanduser().resolve()
        if path not in seen:
            seen.add(path)
            out.append(path)
    return out


def parse_status(text: str) -> dict:
    """`git status --porcelain=v2 --branch`: branch, upstream, ahead, behind, changed paths."""
    info = {"branch": "", "upstream": "", "ahead": 0, "behind": 0, "changed": [], "untracked": 0}
    for line in text.splitlines():
        if line.startswith("# branch.head "):
            info["branch"] = line.split(" ", 2)[2]
        elif line.startswith("# branch.upstream "):
            info["upstream"] = line.split(" ", 2)[2]
        elif line.startswith("# branch.ab "):
            ahead, behind = line.split()[2:4]
            info["ahead"], info["behind"] = int(ahead), -int(behind)
        elif line.startswith(("1 ", "2 ")):
            info["changed"].append(line.split(" ", 8 if line.startswith("1 ") else 9)[-1].split("\t")[0])
        elif line.startswith("u "):
            info["changed"].append(line.split(" ", 10)[-1])
        elif line.startswith("? "):
            info["untracked"] += 1
    return info


async def repo_item(path: Path) -> Item:
    shown = display(path)
    code, status = await git(path, "status", "--porcelain=v2", "--branch")
    if code != 0:
        return Item("git", shown, path.name, status="not a git repository", kind="repo", attention=True,
                    detail=f"{shown}: {status.strip()[-300:] or 'git status failed'}",
                    extra={"path": str(path), "error": True})
    info = parse_status(status)
    _, last = await git(path, "log", "-1", "--format=%cI%x00%s")
    when, _, subject = last.strip().partition("\x00")
    rc, remote = await git(path, "remote", "get-url", "origin")
    remote = remote if rc == 0 else ""
    parts = []
    if info["changed"]:
        parts.append(f"{len(info['changed'])} changed")
    if info["ahead"]:
        parts.append(f"{info['ahead']} unpushed")
    if info["behind"]:
        parts.append(f"{info['behind']} behind")
    status_text = ", ".join(parts) or "clean"
    branch = info["branch"] if info["branch"] != "(detached)" else "detached HEAD"
    detail = [f"Path: {shown}", f"Branch: {branch}" + (f" (tracking {info['upstream']})" if info["upstream"] else
                                                       " (no upstream)")]
    if remote.strip():
        detail.append(f"Remote: {remote.strip()}")
    if subject:
        detail.append(f"Last commit: {subject} ({when[:10]})")
    if info["changed"]:
        listed = info["changed"][:10]
        detail.append("Uncommitted: " + ", ".join(listed) + (f" and {len(info['changed']) - 10} more"
                                                             if len(info["changed"]) > 10 else ""))
    if info["untracked"]:
        detail.append(f"Untracked files: {info['untracked']}")
    return Item("git", shown, path.name, status=status_text, priority=branch, url="", updated=when,
                kind="repo", detail="\n".join(detail), extra={"path": str(path), **info})


async def fetch(cfg: GitConfig) -> list[Item]:
    return list(await asyncio.gather(*(repo_item(p) for p in paths(cfg))))


# Showing a repository (Enter on the tab)

async def show(path: Path, context: int = 3, commits: int = 15) -> str:
    """Status, the uncommitted changes (diff against HEAD) and the latest commits."""
    _, status = await git(path, "status")
    code, diff = await git(path, "diff", "--no-color", "--no-ext-diff", f"-U{context}", "HEAD")
    if code != 0:  # no commits yet
        _, diff = await git(path, "diff", "--no-color", "--no-ext-diff", f"-U{context}")
    _, log = await git(path, "log", f"-{commits}", "--no-color", "--stat", "--format=fuller")
    parts = [f"Repository {display(path)}", "", status.rstrip()]
    parts += ["", "--- uncommitted changes ---", "", diff.rstrip()] if diff.strip() else []
    parts += ["", f"--- latest {commits} commits ---", "", log.rstrip()] if log.strip() else []
    return "\n".join(parts) + "\n"


# The work report

async def emails(cfg: GitConfig, path: Path) -> list[str]:
    _, mine = await git(path, "config", "user.email")
    return list(dict.fromkeys(e.strip() for e in [mine, *cfg.emails] if e.strip()))


async def repo_activity(cfg: GitConfig, path: Path, start: datetime, end: datetime) -> list[Activity]:
    authors = await emails(cfg, path)
    if not authors:
        return []
    iso = lambda t: t.astimezone(timezone.utc).isoformat(timespec="seconds")  # noqa: E731
    code, out = await git(path, "log", "--all", "--no-merges", "--format=%H%x00%aI%x00%s",
                          *(f"--author={a}" for a in authors), f"--since={iso(start)}", f"--until={iso(end)}")
    if code != 0:
        raise SourceError(f"git: {display(path)}: {out.strip()[-200:]}")
    commits = []
    for line in out.splitlines():
        sha, when, subject = (line.split("\x00") + ["", ""])[:3]
        ts = parse_time(when)
        if ts and start <= ts < end:
            commits.append((ts, subject))
    if not commits:
        return []
    commits.sort()
    # The report says how many; the subjects are for the AI, which says what the work was.
    text = f"{len(commits)} commit{'s' if len(commits) != 1 else ''}"
    rc, remote = await git(path, "remote", "get-url", "origin")
    title = remote.strip() if rc == 0 else ""
    return [Activity(key=f"git:{display(path)}", ref=path.name, title=title, when=commits[-1][0].isoformat(),
                     text=text, commits=[s for _, s in commits[:SUBJECTS]])]


async def activity(cfg: GitConfig, start: datetime, end: datetime) -> list[Activity]:
    results = await asyncio.gather(*(repo_activity(cfg, p, start, end) for p in paths(cfg) if p.is_dir()))
    return [a for r in results for a in r]


async def test(cfg: GitConfig) -> str:
    if not cfg.repos:
        raise SourceError("No repositories set")
    good, bad = [], []
    for path in paths(cfg):
        code, _ = await git(path, "rev-parse", "--git-dir")
        (good if code == 0 else bad).append(display(path))
    if bad:
        raise SourceError(f"Not git repositories: {', '.join(bad)}" + (f" (fine: {', '.join(good)})" if good else ""))
    found = {e for p in paths(cfg) for e in await emails(cfg, p)}
    return f"{len(good)} repositories; your commits are found by {', '.join(sorted(found)) or 'no email (set one)'}"

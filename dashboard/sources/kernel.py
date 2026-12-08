"""CVE backport tracking in a kernel-source checkout.

For each CVE in a bug assigned to me and each relevant branch:

- merged: ``origin/<branch>`` has a patch with ``References: … CVE-…`` (or a
  blacklist.conf entry for it)
- pushed: only ``origin/users/<me>/<branch>/for-next`` has it
- local: only my local work branch (``<branch>-for-next``, where the backport
  helper commits) has it: backported, waiting to be pushed
- needed / maybe: scripts/check-kernel-fix asks for a backport and neither
  ref has it yet

Relevant branches are those whose for-next has the CVE, those the script
names, and those already tracked. Branches that get the fix through a merge
from another branch are left to the script, as it does itself.

Everything is read from refs (after ``git fetch origin``); the checkout, its
branches and working tree are never touched.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from dashboard import askpass, logs
from dashboard.config import KernelConfig
from dashboard.models import Item
from dashboard.sources import SourceError, kill_tree

CVE_RE = re.compile(r"\bCVE-\d{4}-\d{4,}\b")
# Batch mode: fail instead of hanging on a password or host key prompt.


async def run_full(cfg: KernelConfig, *args: str, timeout: float = 120) -> tuple[int, str, str]:
    """(exit code, stdout, stderr); exit code 124 on timeout."""
    # No controlling terminal: a tool asking for a password (osc, ssh) must fail, not read the TUI's keys.
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=cfg.path, env={**os.environ, **askpass.ssh_env()},
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.CancelledError:
        kill_tree(proc)
        raise
    except asyncio.TimeoutError:
        kill_tree(proc)
        logs.command_failed(args, 124, "timed out", cfg.path)
        return 124, "", f"timed out after {timeout:.0f}s"
    out_text, err_text = out.decode(errors="replace"), err.decode(errors="replace")
    if proc.returncode not in (0, 1):  # 1 is "no match" for git grep
        logs.command_failed(args, proc.returncode, err_text or out_text, cfg.path)
    return proc.returncode, out_text, err_text


def error_text(err: str, limit: int = 600) -> str:
    """All of a tool's error output on one line (git's reason is rarely in the last line)."""
    text = " ".join(line.strip() for line in err.splitlines() if line.strip())
    return text if len(text) <= limit else text[:limit] + " …"


async def run(cfg: KernelConfig, *args: str, timeout: float = 120, check: bool = True) -> str:
    code, out, err = await run_full(cfg, *args, timeout=timeout)
    if code == 124:
        raise SourceError(f"kernel: {args[0]} {args[1] if len(args) > 1 else ''} timed out")
    # git grep exits 1 when nothing matches; that's not an error.
    if check and code not in (0, 1):
        raise SourceError(f"kernel: {' '.join(args[:2])}: {error_text(err) or f'exit {code}'}")
    return out


async def succeeds(cfg: KernelConfig, *args: str) -> bool:
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=cfg.path, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
    )
    return await proc.wait() == 0


def utc(ts: str) -> str:
    """Git's ISO dates carry the committer's offset; store UTC so they compare as strings."""
    try:
        return datetime.fromisoformat(ts.strip()).astimezone(timezone.utc).isoformat(timespec="seconds")
    except ValueError:
        return ""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# check-kernel-fix

@dataclass
class CheckResult:
    cvss: str = ""
    bug: str = ""
    summary: str = ""  # "ACTION NEEDED!", "NO ACTION NEEDED: …"
    needed: dict[str, str] = field(default_factory=dict)  # branch -> "needed" | "maybe"
    commits: dict[str, str] = field(default_factory=dict)  # branch -> upstream sha to backport
    pending: set[str] = field(default_factory=set)  # branches with a pending PR
    backported: set[str] = field(default_factory=set)
    fixes: list[str] = field(default_factory=list)  # the upstream fix ("Link: …/linus/<sha>")

    def upstream(self) -> list[str]:
        """Every upstream commit named: the fix, then other commits to backport."""
        found = list(self.fixes)
        for sha in self.commits.values():
            if not any(f.startswith(sha) or sha.startswith(f) for f in found):
                found.append(sha)
        return found


ACTION_RE = re.compile(r"^(\S+): MANUAL: (might need )?backport\b(?: of)?\s*([0-9a-f]{7,40}\b)?")
PENDING_RE = re.compile(r"^\s+WW pending PR through origin/users/[^/]+/(.+)/for-next\b")
BACKPORTED_RE = re.compile(r"^\s+origin/(\S+) patches\.\S+")
LINK_RE = re.compile(r"^Link: https?://git\.kernel\.org/linus/([0-9a-f]{7,40})\b")
HEADER_RE = re.compile(r"^Security fix for (CVE-\S+)(?: bsc#(\d+))?(?: with CVSS ([\d.]+))?")


def parse_check(output: str) -> CheckResult:
    """Parse check-kernel-fix's default output. Unknown lines are ignored."""
    result = CheckResult()
    in_backported = False
    for line in output.splitlines():
        if m := HEADER_RE.match(line):
            result.bug, result.cvss = m.group(2) or "", m.group(3) or ""
        elif m := ACTION_RE.match(line):
            result.needed[m.group(1)] = "maybe" if m.group(2) else "needed"
            if m.group(3):
                result.commits[m.group(1)] = m.group(3)
        elif m := LINK_RE.match(line):
            if m.group(1) not in result.fixes:
                result.fixes.append(m.group(1))
        elif m := PENDING_RE.match(line):
            result.pending.add(m.group(1))
        elif line.startswith(("ACTION NEEDED", "NO ACTION NEEDED")):
            result.summary = line.strip()
        elif "already backported in following branches" in line:
            in_backported = True
        elif in_backported and (m := BACKPORTED_RE.match(line)):
            result.backported.add(m.group(1))
        elif in_backported and line.strip() and not line.startswith((" ", "\t")):
            in_backported = False
    return result


def unreadable_check(cve: str, result: CheckResult) -> str:
    """A result that says something must be done but not where: the script's output changed?"""
    if result.summary.startswith("ACTION NEEDED") and not result.needed and not result.pending:
        return (f"check-kernel-fix {cve} says ACTION NEEDED, but no branch could be read from its output "
                "(has its format changed?); see the raw output in the CVE's details")
    if not result.summary:
        return (f"check-kernel-fix {cve}: no verdict line (ACTION NEEDED / NO ACTION NEEDED) in its output "
                "(has its format changed?); see the raw output in the CVE's details")
    return ""


async def check_kernel_fix(cfg: KernelConfig, cve: str) -> tuple[str, str]:
    """(output, problem): problem is "" when the script gave a usable answer."""
    code, out, err = await run_full(cfg, "./scripts/check-kernel-fix", cve, timeout=600)
    result = parse_check(out)
    if result.summary or HEADER_RE.search(out):
        return out, ""
    detail = error_text(err) or error_text(out) or f"exit {code}"
    return out, f"check-kernel-fix {cve} failed (keeping the previous result): {detail}"


async def show(cfg: KernelConfig, *shas: str, context: int = 3) -> str:
    """Upstream commits from the Linux clone: message, changed files and diff (``context`` lines around changes)."""
    code, out, err = await run_full(cfg, "git", "-C", str(cfg.linux_path), "show", "--no-color", "--no-ext-diff",
                                    "--format=fuller", "--stat", "--patch", f"-U{context}", *shas)
    if code != 0:
        raise SourceError(f"git show {' '.join(s[:12] for s in shas)} in {cfg.linux_path} failed ({error_text(err)})")
    return out


# Refs

GIT_LOCKED = ("cannot lock ref", ".lock': File exists", "Unable to create", "index.lock",
              "Another git process seems to be running")


def git_locked(output: str) -> bool:
    """git refused because another git command in the same repository holds a lock."""
    return any(marker in output for marker in GIT_LOCKED)


def fetch_problem(err: str, code: int) -> str:
    """Why `git fetch origin` failed, in words, with git/ssh's own output after it."""
    if code == 124:
        return "git fetch origin timed out"
    if git_locked(err):
        reason = "another git command is running in kernel-source (it holds a lock); try again in a moment"
    elif "Could not resolve hostname" in err or "Name or service not known" in err:
        reason = "can't resolve the git server's name: is the VPN up?"
    elif "Permission denied" in err or "publickey" in err:
        reason = ("ssh couldn't authenticate: the key's passphrase was cancelled or wrong; check again (c) "
                  "to be asked again" if askpass.active() else
                  "ssh couldn't authenticate. A passphrase-protected key needs an ssh-agent "
                  "(eval $(ssh-agent); ssh-add) here; the TUI asks for the passphrase itself")
    elif "Connection timed out" in err or "Connection refused" in err or "No route to host" in err:
        reason = "can't reach the git server: is the VPN up?"
    elif "Host key verification failed" in err:
        reason = "ssh doesn't know the server's host key yet; run `git fetch origin` once in a terminal"
    else:
        reason = "git fetch origin failed"
    return f"{reason} ({error_text(err)})" if err.strip() else reason


async def fetch_origin(cfg: KernelConfig) -> None:
    code, _, err = await run_full(cfg, "git", "fetch", "--quiet", "origin", timeout=900)
    if code != 0:
        raise SourceError(fetch_problem(err, code))


async def for_next_branches(cfg: KernelConfig) -> dict[str, str]:
    """branch -> my for-next ref, e.g. "SL-16.0" -> "origin/users/me/SL-16.0/for-next"."""
    prefix = f"refs/remotes/origin/users/{cfg.user}/"
    out = await run(cfg, "git", "for-each-ref", "--format=%(refname)", prefix)
    refs = {}
    for ref in out.split():
        rest = ref[len(prefix):]
        if rest.endswith("/for-next"):
            refs[rest[: -len("/for-next")]] = ref[len("refs/remotes/"):]
    return refs


async def local_branches(cfg: KernelConfig) -> dict[str, str]:
    """branch -> my local work branch, e.g. "SL-16.1" -> "refs/heads/SL-16.1-for-next"."""
    suffix = cfg.branch_suffix
    if not suffix:
        return {}
    out = await run(cfg, "git", "for-each-ref", "--format=%(refname)", "refs/heads/")
    return {ref[len("refs/heads/"):-len(suffix)]: ref for ref in out.split()
            if ref.endswith(suffix) and len(ref) > len("refs/heads/") + len(suffix)}


async def existing_refs(cfg: KernelConfig, refs: list[str]) -> set[str]:
    out = await run(cfg, "git", "for-each-ref", "--format=%(refname:short)", *(f"refs/remotes/{r}" for r in refs))
    return set(out.split())


def parse_grep(output: str, cves: set[str]) -> dict[str, set[str]]:
    """``git grep`` over several refs -> {ref: CVEs referenced in patches or blacklisted}."""
    found: dict[str, set[str]] = {}
    for line in output.splitlines():
        # "<ref>:<path>:<line>"; refs contain no ':' and paths start with patches. or blacklist.conf
        ref, _, rest = line.partition(":")
        path, _, text = rest.partition(":")
        if path.startswith("patches.") and not text.startswith("References:"):
            continue
        hits = cves.intersection(CVE_RE.findall(text))
        if hits:
            found.setdefault(ref, set()).update(hits)
    return found


async def refs_with_cves(cfg: KernelConfig, refs: list[str], cves: set[str]) -> dict[str, set[str]]:
    if not refs or not cves:
        return {}
    pattern = "|".join(re.escape(c) for c in sorted(cves))
    out = await run(
        cfg, "git", "grep", "-E", "-e", rf"^References:.*({pattern})\b", "-e", rf"^[0-9a-f]{{7,}}\b.*({pattern})\b",
        *refs, "--", "patches.suse", "patches.kernel.org", "blacklist.conf", timeout=300,
    )
    return parse_grep(out, cves)


async def pushed_date(cfg: KernelConfig, cve: str, ref: str) -> str:
    """Commit date of my latest commit mentioning ``cve`` on ``ref``."""
    out = await run(cfg, "git", "log", "-1", "--since=2.years", "--format=%H %cI", "-F", f"--grep={cve}", ref)
    return out.strip()


async def merged_date(cfg: KernelConfig, commit: str, branch_ref: str) -> str:
    """Date of the first merge that brought ``commit`` into ``branch_ref``; "" if it came another way."""
    if not await succeeds(cfg, "git", "merge-base", "--is-ancestor", commit, branch_ref):
        return ""
    out = await run(cfg, "git", "rev-list", "--ancestry-path", "--merges", "--reverse", "--format=%cI",
                    f"{commit}..{branch_ref}", timeout=300)
    # rev-list --format prints "commit <sha>" lines followed by the formatted line.
    dates = [line for line in out.splitlines() if not line.startswith("commit ")]
    return utc(dates[0]) if dates else ""


# Putting it together

STATE_ORDER = ("needed", "maybe", "local", "pushed", "merged")
# Does the upstream commit apply to the branch? (dashboard.sources.applytest; "" = not tried)
APPLIES = {"clean": "applies cleanly", "fuzz": "applies with fuzz (its context needs refreshing)",
           "conflicts": "doesn't apply as it is",
           "breaks": "applies, but a later patch in the series then fails", "": "not checked"}
APPLIES_STYLES = {"clean": "green", "fuzz": "yellow", "conflicts": "red", "breaks": "yellow", "": "dim"}
APPLY_FIELDS = ("applies", "applies_commit", "applies_base", "applies_at")


def stale(checked_at: str, hours: float) -> bool:
    if not checked_at:
        return True
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(checked_at)
    except ValueError:
        return True
    return age.total_seconds() > hours * 3600


async def update(cfg: KernelConfig, store, cves: dict[str, dict], force: bool = False,
                 progress=None, branches_only: bool = False, changed=None) -> list[str]:
    """Refresh tracking for ``cves`` ({cve: {"bug": ..., "title": ...}}). Returns errors.

    ``progress(text, done, total)`` is called before each step: the fetch, checking the
    branches, each check-kernel-fix run, and the apply test. ``changed(busy)`` is called whenever a CVE's
    rows were stored or the CVEs being worked on (the set ``busy``) changed, so a list can
    show each one as soon as it's done. ``branches_only``: just the branch states from the
    refs as they are (e.g. after a backport): no fetch, no check-kernel-fix, no apply test.
    """
    def due(cve: str) -> bool:
        row = store.cve(cve) or {}
        hours = cfg.refresh_hours if row.get("mine", 1) else cfg.watch_refresh_hours
        return force or stale(row.get("checked_at", ""), hours)

    todo = [c for c in cves if due(c)] if cfg.check_script and not branches_only else []
    fetch = cfg.fetch and not branches_only
    total = int(fetch) + 1 + len(todo) + int(not branches_only)  # the last step: the apply test
    step = 0

    def say(text: str) -> None:
        if progress:
            progress(text, step, total)

    def report_changed(busy=()) -> None:
        if changed:
            changed(set(busy))

    errors: list[str] = []
    if fetch:
        say("git fetch origin…")
        await askpass.ensure_ssh_agent()  # asks for the key's passphrase once, in the dashboard
        try:
            await fetch_origin(cfg)
        except SourceError as exc:
            errors.append(f"{exc}. Using the refs from the last successful fetch.")
        step += 1

    for cve, info in cves.items():
        store.save_cve(cve, bug=info.get("bug", ""), title=info.get("title", ""))

    # The last check-kernel-fix results; replaced as it runs again.
    checks: dict[str, CheckResult] = {}
    if cfg.check_script:
        checks = {cve: parse_check((store.cve(cve) or {}).get("output", "")) for cve in cves}

    say("checking branches…")
    step += 1
    for_next = await for_next_branches(cfg)
    local = await local_branches(cfg)
    found = await refs_with_cves(cfg, [*for_next.values(), *local.values()], set(cves))
    in_for_next = {ref: found.get(ref, set()) for ref in for_next.values()}
    in_origin: dict[str, set[str]] = {}  # origin/<branch> -> the CVEs in it, read as needed

    def candidates(cve: str) -> set[str]:
        check = checks.get(cve, CheckResult())
        branches = {b for b, ref in [*for_next.items(), *local.items()] if cve in found.get(ref, ())}
        return branches | set(check.needed) | check.pending | {row["branch"] for row in store.cve_branches(cve)}

    async def read_origin(branches: set[str]) -> None:
        refs = [f"origin/{b}" for b in sorted(branches) if f"origin/{b}" not in in_origin]
        if refs:
            hits = await refs_with_cves(cfg, sorted(await existing_refs(cfg, refs)), set(cves))
            in_origin.update({ref: hits.get(ref, set()) for ref in refs})

    all_rows: dict[str, list[dict]] = {}

    async def settle(cve: str) -> None:
        """The CVE's rows from the refs and its check, stored at once."""
        branches = candidates(cve)
        await read_origin(branches)
        previous = {row["branch"]: row for row in store.cve_branches(cve)}
        check = checks.get(cve, CheckResult())
        rows = []
        for branch in sorted(branches):
            prev = previous.get(branch, {})
            fn_ref = for_next.get(branch)
            pushed = fn_ref is not None and cve in in_for_next.get(fn_ref, set())
            backported = branch in local and cve in found.get(local[branch], set())
            merged = cve in in_origin.get(f"origin/{branch}", set())
            row = {"branch": branch, "pushed_at": prev.get("pushed_at", ""), "merged_at": prev.get("merged_at", ""),
                   **{k: prev.get(k, "") for k in APPLY_FIELDS}}
            if pushed and not row["pushed_at"]:
                commit, _, date = (await pushed_date(cfg, cve, fn_ref)).partition(" ")
                row["pushed_at"] = utc(date) if date else now()
                row["_commit"] = commit
            if merged:
                if not row["merged_at"]:
                    commit = row.get("_commit")
                    if not commit and pushed:
                        commit = (await pushed_date(cfg, cve, fn_ref)).partition(" ")[0]
                    row["merged_at"] = (await merged_date(cfg, commit, f"origin/{branch}") if commit else "") or now()
                row["state"] = "merged"
            elif pushed:
                row["state"] = "pushed"
            elif backported:
                row["state"] = "local"
            elif branch in check.needed:
                row["state"] = check.needed[branch]
            else:
                continue  # no longer relevant (e.g. the push was dropped)
            row.pop("_commit", None)
            rows.append(row)
        all_rows[cve] = rows
        store.set_cve_branches(cve, rows)

    # Every CVE from the refs as they are now (one read of origin for all), then each one
    # check-kernel-fix looks at again.
    await read_origin(set().union(*(candidates(cve) for cve in cves)) if cves else set())
    for cve in cves:
        await settle(cve)
    report_changed()
    for i, cve in enumerate(todo, 1):
        say(f"check-kernel-fix {cve} ({i} of {len(todo)})…")
        report_changed({cve})
        output, problem = await check_kernel_fix(cfg, cve)
        step += 1
        if problem:
            errors.append(problem)
            continue  # the stored result from the last good run stays
        result = parse_check(output)
        if unread := unreadable_check(cve, result):
            errors.append(unread)
        store.save_cve(cve, cvss=result.cvss, summary=result.summary, output=output, checked_at=now())
        checks[cve] = result
        await settle(cve)
    report_changed()

    def tested(done: set[str]) -> None:  # settle() stored the rest
        for cve in done:
            store.set_cve_branches(cve, all_rows[cve])
        report_changed()

    try:
        if not branches_only:
            errors += await test_applies(cfg, all_rows, checks, say, report_changed, tested)
    except (SourceError, OSError) as exc:
        errors.append(f"couldn't check whether the CVEs' commits apply: {exc}")
    return errors


async def test_applies(cfg: KernelConfig, all_rows: dict[str, list[dict]], checks: dict[str, CheckResult],
                       say=lambda text: None, working=lambda cves: None, tested=lambda cves: None) -> list[str]:
    """Try each CVE's upstream commit on the branches that still need it; the results go into the rows.

    Like the git-fixes check (dashboard.sources.applytest): only with rapidquilt, an upstream clone and a
    kernel-source checkout without uncommitted changes. A result is kept while the commit is the same and
    the branch hasn't moved, and after it moved for refresh_hours. ``working(cves)`` is called before a
    branch is tried, ``tested(cves)`` after, with the CVEs whose rows it changes. Returns errors.
    """
    from dashboard.sources import applytest  # it imports this module

    linux = cfg.linux_path
    if not applytest.available() or not linux.name or not (linux / ".git").exists():
        return []
    wanted: dict[str, dict[str, list[dict]]] = {}  # branch -> {commit as check-kernel-fix wrote it: rows}
    owner: dict[int, str] = {}  # id(row) -> its CVE
    for cve, rows in all_rows.items():
        commits = checks.get(cve, CheckResult()).commits
        for row in rows:
            owner[id(row)] = cve
            if row["state"] in ("needed", "maybe") and commits.get(row["branch"]):
                wanted.setdefault(row["branch"], {}).setdefault(commits[row["branch"]], []).append(row)
    if not wanted or not await applytest.clean_checkout(cfg):
        return []

    async def resolve(*args: str) -> str:
        return (await run(cfg, "git", *args, "rev-parse", "--verify", "--quiet", check=False)).strip()

    todo: dict[str, tuple[str, dict[str, list[dict]]]] = {}  # branch -> (base, {full sha: rows})
    for branch, by_commit in sorted(wanted.items()):
        base = (await run(cfg, "git", "rev-parse", "--verify", "--quiet", f"origin/{branch}^{{commit}}",
                          check=False)).strip()
        if not base:
            continue
        for short, rows in by_commit.items():
            sha = (await run(cfg, "git", "-C", str(linux), "rev-parse", "--verify", "--quiet", f"{short}^{{commit}}",
                             check=False)).strip()
            if not sha:
                continue  # not in the upstream clone (yet)
            for row in rows:
                if row["applies_commit"] == sha and (row["applies_base"] == base or not stale(row["applies_at"],
                                                                                              cfg.refresh_hours)):
                    continue
                todo.setdefault(branch, (base, {}))[1].setdefault(sha, []).append(row)
    errors = []
    for i, (branch, (base, by_sha)) in enumerate(todo.items(), 1):
        say(f"does it apply? {branch} ({i} of {len(todo)})…")
        affected = {owner[id(row)] for rows in by_sha.values() for row in rows}
        working(affected)
        try:
            results = await applytest.try_commits(cfg, base, list(by_sha), "cves")
        except SourceError as exc:
            errors.append(f"couldn't check whether the CVEs' commits apply to {branch}: {exc}")
            results = {}
        for sha, rows in by_sha.items():
            for row in rows:  # also a failure: not retried until the branch moves
                row.update(applies=results.get(sha, ""), applies_commit=sha, applies_base=base, applies_at=now())
        tested(affected)
    return errors


# My work in kernel-source, for the report's AI

TAG_RE = re.compile(r"\b(bsc#\d+|jsc#[A-Z][A-Z0-9]*-\d+|CVE-\d{4}-\d{4,})\b")


@dataclass
class KernelCommit:
    subject: str  # the commit's subject, e.g. "drm/foo: Fix bar (CVE-… bsc#…)."
    tags: list[str]  # bsc#…, jsc#…, CVE-… named in it
    branches: dict[str, str]  # branch -> "for-next" (pushed, not merged yet) or "merged"
    date: str = ""  # commit date (ISO)


async def history(cfg: KernelConfig, start: datetime, end: datetime) -> list[KernelCommit]:
    """My commits on origin within [start, end): pushed to my user branches or merged into release branches.

    The same patch on several branches is one entry. Only refs are read (no fetch, nothing changed).
    """
    email = (await run(cfg, "git", "config", "user.email")).strip()
    if not email:
        raise SourceError("kernel: no git user.email in kernel-source; can't tell which commits are mine")
    prefix = f"refs/remotes/origin/users/{cfg.user}/"
    mine = (await run(cfg, "git", "for-each-ref", "--format=%(refname)", prefix)).split()
    refs: dict[str, tuple[str, str]] = {}  # ref -> (branch, state)
    for ref in mine:
        branch = ref[len(prefix):].rsplit("/", 1)[0]  # users/me/SL-16.1/for-next, users/me/SL-16.1/topic
        refs[ref[len("refs/remotes/"):]] = (branch, "for-next")
    releases = await existing_refs(cfg, sorted({f"origin/{b}" for b, _ in refs.values()}))
    for ref in releases:
        refs[ref] = (ref[len("origin/"):], "merged")
    commits: dict[str, KernelCommit] = {}
    for ref, (branch, state) in refs.items():
        out = await run(cfg, "git", "log", "--no-merges", f"--author={email}", f"--since={start.isoformat()}",
                        f"--until={end.isoformat()}", "--format=%cI%x09%s", ref, "--", timeout=300)
        for line in out.splitlines():
            date, _, subject = line.partition("\t")
            subject = subject.strip()
            if not subject:
                continue
            c = commits.setdefault(subject, KernelCommit(subject, list(dict.fromkeys(TAG_RE.findall(subject))), {},
                                                        date))
            if c.branches.get(branch) != "merged":
                c.branches[branch] = state
            c.date = min(c.date, date)
    return sorted(commits.values(), key=lambda c: c.date)


# Display

STATE_STYLES = {"needed": "bold red", "maybe": "yellow", "local": "magenta", "pushed": "cyan", "merged": "green"}


def overall_state(states: list[str]) -> str:
    """The least finished state across branches: needed < maybe < pushed < merged."""
    if not states:
        return "no branches"
    return min(states, key=STATE_ORDER.index)


def _day(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts).astimezone().strftime("%Y-%m-%d")
    except ValueError:
        return ""


DONE_STATES = ("pushed", "merged")
SENTINEL = "kernel-security-sentinel@lists.suse.com"  # where modify-bugs --resolved-cve hands bugs back


def ownership(row: dict) -> str:
    """"" while mine; else "handed back" (I marked it handled) or "reassigned" (someone else took it)."""
    if row.get("mine", 1):
        return ""
    return "handed back" if row.get("handled_at") else "reassigned"


def not_handled(branches: list[dict]) -> list[str]:
    """Why a CVE can't be marked as handled yet: branches that aren't pushed or merged."""
    if not branches:
        return ["no branches known (check-kernel-fix found none, or hasn't run)"]
    return [f"{b['branch']} {b['state']}" for b in branches if b["state"] not in DONE_STATES]


async def hand_back(cfg: KernelConfig, bug: str) -> None:
    """Mark a CVE bug as handled: kernel-source's `modify-bugs -B <bug> --resolved-cve` reassigns it to the
    security team with a private "All branches handled" comment (as b2tf's "Mark as handled")."""
    script = cfg.path / "scripts/python/modify-bugs"
    if not script.exists():
        raise SourceError(f"{script} not found; is kernel-source up to date?")
    code, out, err = await run_full(cfg, str(script), "-B", bug, "--resolved-cve", timeout=180)
    if code != 0:
        raise SourceError(f"modify-bugs failed for bug {bug}: {error_text(err or out) or f'exit code {code}'}")


DEADLINE_STYLES = {"none": "dim", "done": "dim", "ok": "", "soon": "yellow", "late": "bold red"}
SOON_DAYS = 7


def deadline_info(deadline: str, done: bool, today: date | None = None) -> dict:
    """How a CVE stands against its bug's deadline: {"text", "state", "days"} (days: until it, < 0 late).

    state: none (no deadline), done (every branch pushed or merged), late, soon (within a week), ok.
    """
    try:
        due = date.fromisoformat(deadline[:10])
    except ValueError:
        return {"text": "", "state": "none", "days": None}
    days = (due - (today or date.today())).days
    when = "today" if days == 0 else f"in {days}d" if days > 0 else f"{-days}d late"
    state = "done" if done else "late" if days < 0 else "soon" if days <= SOON_DAYS else "ok"
    return {"text": f"{due:%Y-%m-%d} {when}" if not done else f"{due:%Y-%m-%d}", "state": state, "days": days}


def applies_of(row: dict) -> str:
    """Whether the commit applies to a branch that still needs it ("" when unknown or no longer needed)."""
    return row.get("applies", "") if row["state"] in ("needed", "maybe") else ""


def cve_items(store, bug_url: str, today: date | None = None) -> list[Item]:
    """Items for the CVEs tab: every CVE that was ever mine; mine first, soonest deadline first."""
    def order(row: dict) -> tuple:
        return (not row.get("mine", 1), row.get("deadline") or "9999", row["cve"])

    items = []
    for row in sorted(store.cves(), key=order):
        branches = store.cve_branches(row["cve"])
        owner = ownership(row)
        done = bool(branches) and not not_handled(branches)
        deadline = deadline_info(row.get("deadline", ""), done, today)
        lines = []
        for b in branches:
            dates = []
            if b["merged_at"]:
                dates.append(f"merged {_day(b['merged_at'])}")
            if b["pushed_at"]:
                dates.append(f"pushed {_day(b['pushed_at'])}")
            applies = applies_of(b)
            lines.append(f"{b['branch']}: {b['state']}" + (f" ({', '.join(dates)})" if dates else "")
                         + (f", {b['applies_commit'][:12]} {APPLIES[applies]}" if applies else ""))
        if row["checked_at"]:
            lines.append(f"\ncheck-kernel-fix, run {_day(row['checked_at'])}: {row['summary'] or '?'}")
            lines.append(row["output"].rstrip())
        states = [b["state"] for b in branches]
        if deadline["state"] != "none":
            met = " (every branch is pushed or merged)" if done else ""
            lines.insert(0, f"Deadline: {deadline['text']}{met}\n")
        if owner == "handed back":
            lines.insert(0, f"Handed back to the security team {_day(row['handled_at'])}; watched in case a "
                            "branch needs the fix again.\n")
        elif owner == "reassigned":
            lines.insert(0, f"No longer assigned to me (since {_day(row['released_at'])}); still watched.\n")
        unfinished = any(s in ("needed", "maybe") for s in states)
        items.append(Item(
            source="cves",
            id=row["cve"],
            title=row["title"],
            status=overall_state(states),
            priority=row["cvss"],
            url=f"{bug_url.rstrip('/')}/show_bug.cgi?id={row['bug']}" if row["bug"] else "",
            updated=max([b["merged_at"] or b["pushed_at"] for b in branches] or [""]),
            kind="cve",
            detail="\n".join(lines),
            # Mine: anything unfinished. Handed back: only if a branch needs the fix again.
            # Reassigned to someone else: theirs to finish, so no flag.
            attention=(unfinished or deadline["state"] == "late" and not owner) and owner != "reassigned",
            extra={"bug": row["bug"], "branches": [(b["branch"], b["state"]) for b in branches],
                   "commits": parse_check(row["output"]).upstream(),
                   "applies": {b["branch"]: applies_of(b) for b in branches if applies_of(b)},
                   "owner": owner, "not_handled": not_handled(branches), "deadline": deadline},
        ))
    return items

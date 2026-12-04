"""Upstream fixes my kernel-source backports are missing (the git-fixes package).

``git-suse`` lists what a branch has backported (and blacklisted), ``git-fixes`` finds later
upstream commits whose Fixes: tag names one of those. Each is assigned to whoever backported
the patch being fixed; this keeps mine. Like kernel-source's scripts/git-fixes, but reading
``origin/<branch>``, so the checkout is never touched.

The list per branch is cached. Whether a fix has since been backported (local work branch,
for-next, merged) is worked out from git each time, see ``branch_states``.
"""

from __future__ import annotations

import asyncio
import csv
import re
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from dashboard.backport import scratch_root
from dashboard.config import KernelConfig
from dashboard.models import Item
from dashboard.sources import SourceError
from dashboard.sources.kernel import error_text, fetch_origin, parse_check, run, run_full, stale

UPSTREAM = "origin/master"
TIMEOUT = 600  # git-fixes keeps running forever on a bad revision, so refs are checked first too
BODY_LIMIT = 4000
LINE_RE = re.compile(r"^([^;]*);([0-9a-f]{40});([^;]*);(.*)$")
STABLE_RE = re.compile(r"^cc:.*\bstable@(vger\.)?kernel\.org", re.I | re.M)
# Lines a backport or blacklist entry adds: "Git-commit: <sha>" in a patch, "<sha> # why" in blacklist.conf
HANDLED_RE = re.compile(r"^\+(?:(?:Git-commit|Alt-commit|No-fix):\s*)?([0-9a-f]{40})\b", re.I | re.M)
STATE_STYLES = {"needed": "", "local": "yellow", "pushed": "cyan"}
# Does the fix apply to the branch, at its sorted place in series.conf? "" = not checked.
APPLIES = {"clean": "applies cleanly", "conflicts": "doesn't apply as it is",
           "breaks": "applies, but a later patch in the series then fails", "": "not checked"}
APPLIES_STYLES = {"clean": "green", "conflicts": "red", "breaks": "yellow", "": "dim"}


def unavailable(cfg: KernelConfig) -> str:
    """Why the list can't be made; "" when it can."""
    if not cfg.gitfix_branches:
        return "No branches to check: set them in Settings (S), CVEs."
    if not cfg.enabled:
        return "Needs the kernel-source checkout and user: Settings (S), CVEs."
    if not cfg.linux_path.name or not (cfg.linux_path / ".git").exists():
        return "Needs an upstream Linux clone: Settings (S), CVEs, or $LINUX_GIT."
    missing = [tool for tool in ("git-fixes", "git-suse") if not shutil.which(tool)]
    return f"{' and '.join(missing)} not installed (package git-fixes)." if missing else ""


def cache_name(branch: str) -> str:
    return f"gitfixes:{branch}"


def due(cfg: KernelConfig, store) -> bool:
    cached = [store.load_cache(cache_name(b)) for b in cfg.gitfix_branches]
    return any(c is None or stale(c[0], cfg.gitfix_hours)
               or any("category" not in i.extra or "applies" not in i.extra for i in c[1])  # listed by an older version
               for c in cached)


async def show(cfg: KernelConfig, sha: str) -> str:
    """The upstream commit: message, changed files and diff."""
    code, out, err = await run_full(cfg, "git", "-C", str(cfg.linux_path), "show", "--no-color", "--no-ext-diff",
                                    "--format=fuller", "--stat", "--patch", sha)
    if code != 0:
        raise SourceError(f"git show {sha[:12]} in {cfg.linux_path} failed ({error_text(err)})")
    return out


async def fetch_upstream(cfg: KernelConfig) -> None:
    """git fetch in the upstream clone (remote refs only), at most every ``gitfix_hours``."""
    linux = str(cfg.linux_path)
    head = Path((await run(cfg, "git", "-C", linux, "rev-parse", "--absolute-git-dir")).strip()) / "FETCH_HEAD"
    if head.exists() and time.time() - head.stat().st_mtime < cfg.gitfix_hours * 3600:
        return
    code, _, err = await run_full(cfg, "git", "-C", linux, "fetch", "--quiet", "origin", timeout=1800)
    if code != 0:
        raise SourceError(f"git fetch in {linux} failed ({error_text(err)})")


async def categories(cfg: KernelConfig, shas: list[str]) -> dict[str, str]:
    """{sha: SUSE subsystem, e.g. "GRAPHICS"} from suse-get-maintainers; empty without it (it's only a label)."""
    if not shas or not shutil.which("suse-get-maintainers"):
        return {}
    # --skip-headers: otherwise a SUSE reviewer named in the commit can take the subsystem's place.
    code, out, _ = await run_full(cfg, "suse-get-maintainers", "--csv", "--no-db", "--skip-headers", "--kernel-tree",
                                  str(cfg.linux_path), *(f"--sha={sha}" for sha in shas), timeout=TIMEOUT)
    return {row[0]: row[1] for row in csv.reader(out.splitlines()) if len(row) > 1} if code == 0 else {}


async def branch_fixes(cfg: KernelConfig, branch: str, email: str) -> list[Item]:
    """My missing fixes for one branch."""
    linux, ref = str(cfg.linux_path), f"origin/{branch}"
    base = (await run(cfg, "git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")).strip()
    if not base:
        raise SourceError(f"there is no {ref}")
    version = re.search(r"^SRCVERSION=[\"']?([\w.-]+)", await run(cfg, "git", "show", f"{base}:rpm/config.sh"), re.M)
    if not version:
        raise SourceError(f"no SRCVERSION in rpm/config.sh on {ref}")
    tag = f"v{version.group(1)}"
    for rev in (tag, UPSTREAM):
        if not (await run(cfg, "git", "-C", linux, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")).strip():
            raise SourceError(f"{linux} has no {rev}")
    with tempfile.TemporaryDirectory(prefix="dashboard-gitfixes-") as tmp:
        commits, blacklist, paths = f"{tmp}/commits", f"{tmp}/blacklist", f"{tmp}/paths"
        code, out, err = await run_full(cfg, "git-suse", "--repo", str(cfg.path), "--file", commits, "--blacklist",
                                        blacklist, "--path-blacklist", paths, base, timeout=TIMEOUT)
        if code != 0:
            raise SourceError(f"git-suse: {error_text(err or out) or f'exit {code}'}")
        code, out, err = await run_full(
            cfg, "git-fixes", "--repo", linux, "--file", commits, "--blacklist", blacklist, "--path-blacklist", paths,
            "--parsable", "--patch", "--committer", email, f"{tag}..{UPSTREAM}", timeout=TIMEOUT)
        if code != 0:
            raise SourceError(f"git-fixes: {error_text(err or out) or f'exit {code}'}")
    patches: dict[str, list[str]] = {}  # upstream sha -> the SUSE patches it fixes
    for line in out.splitlines():
        if (m := LINE_RE.match(line)) and m.group(1) == email:
            patches.setdefault(m.group(2), []).append(m.group(3))
    if not patches:
        return []
    log = await run(cfg, "git", "-C", linux, "log", "--no-walk=unsorted", "--format=%H%x00%ct%x00%s%x00%B%x01", *patches)
    category = await categories(cfg, list(patches))
    items = []
    for record in log.split("\x01"):
        sha, _, rest = record.strip().partition("\x00")
        if sha not in patches:
            continue
        when, subject, body = rest.split("\x00", 2)
        items.append(Item(
            source="gitfixes", id=sha[:12], title=subject, kind="gitfix",
            url=f"https://git.kernel.org/linus/{sha}", detail=body.strip()[:BODY_LIMIT],
            updated=datetime.fromtimestamp(int(when), timezone.utc).isoformat(),
            extra={"sha": sha, "base": base, "stable": bool(STABLE_RE.search(body)),
                   "category": category.get(sha, ""),
                   "patches": [p for p in patches[sha] if p]},
        ))
    return items


# Do they apply?

async def clean_checkout(cfg: KernelConfig) -> bool:
    """No uncommitted changes to tracked files in the kernel-source checkout."""
    return not (await run(cfg, "git", "status", "--porcelain", "--untracked-files=no")).strip()


async def check_applies(cfg: KernelConfig, fixes: list[Item], progress=lambda done: None) -> None:
    """Set extra["applies"] of one branch's fixes: each is tried alone, at its sorted place in the full series.

    Works in a temporary worktree of the branch in the scratch directory. rapidquilt's dry run of a whole
    series takes a fraction of a second and agrees with sequence-patch, which is what backporting uses.
    """
    base, linux = fixes[0].extra["base"], str(cfg.linux_path)
    top = scratch_root(cfg) / "gitfixes"
    tree, out_dir = top / "kernel-source", top / "tree"

    async def clean_up() -> None:
        await run(cfg, "git", "worktree", "remove", "--force", str(tree), check=False)
        await asyncio.to_thread(shutil.rmtree, top, ignore_errors=True)

    async def must(what: str, *args: str) -> str:
        code, out, err = await run_full(cfg, *args, timeout=TIMEOUT)
        if code != 0:
            raise SourceError(f"{what}: {error_text((err or out)[-600:]) or f'exit {code}'}")
        return out

    in_tree = ("env", "-C", str(tree), f"LINUX_GIT={linux}")
    await clean_up()  # left over from a run that was killed
    try:
        top.mkdir(parents=True)
        await must("git worktree", "git", "worktree", "add", "--quiet", "--force", "--detach", str(tree), base)
        # The series as it is: creates the vanilla tree and the list of patches that apply to it.
        out = await must("the series doesn't apply as it is", *in_tree, "./scripts/sequence-patch", "--rapid",
                         f"--dir={out_dir}")
        expanded = re.search(r"^\[ Tree: (\S+) \]", out, re.M)
        vanilla = next(out_dir.glob("linux-*.orig"), None)
        if not expanded or not vanilla:
            raise SourceError("sequence-patch made no tree")
        series = [p for p in (Path(expanded.group(1)) / "series").read_text().split("\n") if p]
        await asyncio.to_thread(shutil.rmtree, expanded.group(1), ignore_errors=True)

        # Written by git and kept as bytes: some kernel files aren't UTF-8.
        diffs = top / "diffs"
        await must("git log", "git", "-C", linux, "log", "--no-walk=unsorted", "--no-renames", "--binary", "-p",
                   "--format=%x01%H%x00%s", f"--output={diffs}", *(i.extra["sha"] for i in fixes))
        names = {}
        for m in re.finditer(rb"^\x01([0-9a-f]{40})\x00([^\n]*)\n(.*?)(?=^\x01[0-9a-f]{40}\x00|\Z)",
                             diffs.read_bytes(), re.M | re.S):
            sha = m.group(1).decode()
            names[sha] = f"patches.suse/git-fix-{sha}.patch"
            # series_insert sorts by Git-commit; the mainline tag only has to be there.
            (tree / names[sha]).write_bytes(
                b"From: x <x@x>\nSubject: %s\nGit-commit: %s\nPatch-mainline: v6.13\nReferences: git-fixes\n\n---\n%s"
                % (m.group(2), m.group(1), m.group(3)))
        await must("series_insert", *in_tree, "./scripts/git_sort/series_insert", *names.values())
        position = {p: n for n, p in enumerate(series)}
        ours, place, after = set(names.values()), {}, len(series)
        for name in reversed(re.findall(r"^\s*(?:[+-]\S+\s+)*(patches\.\S+)", (tree / "series.conf").read_text(), re.M)):
            if name in ours:
                place[name] = after
            else:
                after = position.get(name, after)

        for n, fix in enumerate(fixes):
            progress(n)
            name = names.get(fix.extra["sha"])
            if name not in place:
                continue
            at = place[name]
            (vanilla / "series").write_text("\n".join([*series[:at], name, *series[at:]]) + "\n")
            code, out, err = await run_full(cfg, "rapidquilt", "push", "--all", "--dry-run", "--quiet", "--color", "never",
                                            "--directory", str(vanilla), "--patch-directory", str(tree), timeout=TIMEOUT)
            failed = re.findall(r"^Patch (\S+) FAILED", out + "\n" + err, re.M)
            fix.extra["applies"] = "clean" if code == 0 else "conflicts" if name in failed else "breaks" if failed else ""
    finally:
        await clean_up()


async def check(cfg: KernelConfig, store, progress=None) -> list[str]:
    """Refresh every branch's list in the store; a branch that fails keeps its old one. Returns errors."""
    total = 1 + len(cfg.gitfix_branches)

    def say(text: str, done: int) -> None:
        if progress:
            progress(text, done, total)

    errors = []
    say("fetching kernel-source and upstream…", 0)
    for wanted, fetch in ((cfg.fetch, fetch_origin), (cfg.gitfix_fetch, fetch_upstream)):
        if wanted:
            try:
                await fetch(cfg)
            except SourceError as exc:
                errors.append(f"{exc}. Using the refs from the last successful fetch.")
    email = (await run(cfg, "git", "config", "user.email")).strip()
    if not email:
        return errors + ["No git user.email in kernel-source, so it's unknown which fixes are yours."]
    try_them = bool(shutil.which("rapidquilt")) and await clean_checkout(cfg)
    for i, branch in enumerate(cfg.gitfix_branches, 1):
        name = f"{branch} ({i} of {len(cfg.gitfix_branches)})"
        say(f"{name}…", i)
        try:
            fixes = await branch_fixes(cfg, branch, email)
        except SourceError as exc:
            errors.append(f"{branch}: {exc}")
            continue
        # A result holds as long as the branch hasn't moved.
        before = {f.extra["sha"]: f.extra.get("applies", "") for f in (store.load_cache(cache_name(branch)) or ("", []))[1]
                  if fixes and f.extra["base"] == fixes[0].extra["base"]}
        for fix in fixes:
            fix.extra["applies"] = before.get(fix.extra["sha"], "")
        todo = [fix for fix in fixes if not fix.extra["applies"]]
        if todo and try_them:
            try:
                await check_applies(cfg, todo, lambda n: say(f"{name}: does it apply? {n + 1} of {len(todo)}…", i))
            except (SourceError, OSError) as exc:
                errors.append(f"{branch}: couldn't check which fixes apply: {exc}")
        store.save_cache(cache_name(branch), fixes)
    return errors


# What happened to the fixes since

async def handled_in(cfg: KernelConfig, base: str, ref: str) -> set[str]:
    """Upstream commits backported or blacklisted on ``ref`` since ``base``."""
    if not (await run(cfg, "git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")).strip():
        return set()
    diff = await run(cfg, "git", "diff", "--no-color", "--no-ext-diff", "-U0", f"{base}...{ref}", "--",
                     "patches.suse", "blacklist.conf", timeout=300)
    return {sha.lower() for sha in HANDLED_RE.findall(diff)}


async def branch_states(cfg: KernelConfig, store) -> dict[str, dict[str, str]]:
    """{branch: {sha: "local" | "pushed" | "merged"}} for listed fixes that are no longer just "needed"."""
    states: dict[str, dict[str, str]] = {}
    for branch in cfg.gitfix_branches:
        cached = store.load_cache(cache_name(branch))
        if not cached or not cached[1]:
            continue
        base = cached[1][0].extra["base"]
        found = states.setdefault(branch, {})
        for state, ref in (("local", f"refs/heads/{branch}{cfg.branch_suffix}"),  # later ones win
                           ("pushed", f"refs/remotes/origin/users/{cfg.user}/{branch}/for-next"),
                           ("merged", f"refs/remotes/origin/{branch}")):
            found.update(dict.fromkeys(await handled_in(cfg, base, ref), state))
    return states


# Display

def combine(cfg: KernelConfig, store, states: dict[str, dict[str, str]]) -> list[Item]:
    """One item per upstream commit with its state per branch; needed ones first, then newest first."""
    hidden = store.hidden_gitfixes()
    # Fixes for CVEs I track: they need the CVE's References, not "git-fixes".
    cves = {sha: row["cve"] for row in store.cves() for sha in parse_check(row["output"]).commits.values()}
    merged: dict[str, Item] = {}
    for branch in cfg.gitfix_branches:
        for fix in (store.load_cache(cache_name(branch)) or ("", []))[1]:
            sha = fix.extra["sha"]
            state = states.get(branch, {}).get(sha, "needed")
            if state == "merged":
                continue
            item = merged.setdefault(sha, fix)
            item.extra.setdefault("branches", {})[branch] = state
            item.extra.setdefault("fixes", {})[branch] = fix.extra["patches"]
            if state == "needed":
                item.extra.setdefault("apply", {})[branch] = fix.extra.get("applies", "")
    for item in merged.values():
        branches = item.extra["branches"]
        item.extra["cve"] = cves.get(item.extra["sha"], "")
        item.extra["hidden"] = all((item.id, b) in hidden for b in branches)
        item.status = "needed" if "needed" in branches.values() else next(iter(branches.values()))
        apply = item.extra.setdefault("apply", {})
        lines = [f"{b}: {s}" + (f", {APPLIES[apply[b]]}" if b in apply else "") + "".join(f"\n  fixes {p}" for p in item.extra["fixes"][b]) for b, s in branches.items()]
        if category := item.extra.setdefault("category", ""):
            lines.insert(0, f"Category: {category}")
        item.detail = "\n".join(lines) + f"\n\n{item.detail}"
    return sorted(merged.values(), key=lambda i: (i.status == "needed", i.updated), reverse=True)


def category(item: Item) -> str:
    return item.extra["category"] or "Other"


def matches(item: Item, query: str) -> bool:
    """Every word must occur in the hash, subject, branches or patch names. ":stable" keeps fixes
    tagged for stable, ":clean", ":conflicts" and ":breaks" go by whether they apply, and ":hidden"
    shows the hidden ones (left out otherwise)."""
    words = query.lower().split()
    if any(f":{result}" in words and result not in item.extra["apply"].values() for result in APPLIES if result):
        return False
    if item.extra["hidden"] != (":hidden" in words) or (":stable" in words and not item.extra["stable"]):
        return False
    patches = [p for names in item.extra["fixes"].values() for p in names]
    text = " ".join([item.extra["sha"], item.extra["cve"], item.extra["category"], item.title, *item.extra["branches"], *patches]).lower()
    return all(word in text for word in words if not word.startswith(":"))


def to_backport(items: list[Item], branches: list[str]) -> dict[str, str]:
    """{branch: "sha sha …"} of what each branch still needs, oldest first (later fixes build on earlier ones)."""
    out = {}
    for branch in branches:
        shas = [i.extra["sha"] for i in sorted(items, key=lambda i: i.updated)
                if i.extra["branches"].get(branch) == "needed"]
        if shas:
            out[branch] = " ".join(shas)
    return out

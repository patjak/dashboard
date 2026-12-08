"""Backport upstream commits into a kernel-source branch, like ``b2tf suse-fixes``.

Everything is local: commits go to ``<branch><suffix>`` (e.g. SL-16.0-for-next)
in a dedicated git worktree, so the main checkout is never touched, and
nothing is ever pushed. Per commit:

1. skip it when it is already backported (Git-commit/Alt-commit/No-fix tag),
   blacklisted, or part of the base kernel version;
2. format-patch it from the upstream clone and add the SUSE tags
   (Git-commit, Patch-mainline, References, Acked-by);
3. insert it into series.conf with scripts/git_sort/series_insert;
4. check that it applies: sequence everything before it, dry-run the patch
   itself (exact hunk results), then sequence the whole series to catch
   later patches that would need a refresh;
5. let the user decide, then commit with scripts/log, blacklist it, use an
   Alt-commit when an identical patch is already there, or leave it in the
   worktree for fixing by hand.
"""

from __future__ import annotations

import asyncio
import getpass
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from dashboard import askpass, locks, logs
from dashboard.config import STATE_DIR, KernelConfig, OllamaConfig
from dashboard.sources import SourceError, kill_tree
from dashboard.sources.kernel import CheckResult, error_text, git_locked, parse_check

BLACKLIST_REASONS = ("comment fixes", "documentation fixes", "not applicable", "config disabled",
                     "Will be unblacklisted by DRM backport")


class BackportError(SourceError):
    """Setting up the branch failed; nothing was backported."""


class BackportAborted(BackportError):
    """The user backed out; the patch being worked on is undone."""


# What a question dialog answers when the user presses Esc: "get me out of here".
ABORT = "\x1b"


class Ui(Protocol):
    def log(self, text: str, style: str = "") -> None: ...

    async def ask(self, question: str, choices: list[tuple[str, str]], default: str) -> str:
        """Return the key of the chosen (key, label) pair."""
        ...

    async def text(self, question: str) -> str: ...

    async def prompt(self, question: str) -> str:
        """A line typed under the log (not a dialog); empty when the user is done."""
        ...

    async def view(self, title: str, text: str, remake=None, sha: str = "", linux: Path | None = None) -> None:
        """Show ``text``; ``remake(context)`` makes it again with that many context lines (an awaitable), and
        ``sha``/``linux`` name the upstream commit it is about (the viewer's AI review can look at its code)."""
        ...

    async def compare(self, title: str, left: Path, right: Path) -> None:
        """Show two files side by side (read-only)."""
        ...

    async def edit(self, path: Path) -> bool:
        """Open ``path`` in the user's editor and wait for it; False if no editor could run."""
        ...


@dataclass
class Outcome:
    sha: str
    subject: str
    result: str  # committed, alt-commit, blacklisted, kept, skipped, already, failed
    detail: str = ""


FUZZ = 2  # patch(1)'s default: how much context may differ for "refresh with fuzz"


@dataclass
class ApplyCheck:
    applies: bool  # the whole series applies with the new patch
    own_ok: bool  # the new patch itself applies on top of what comes before it
    report: list[str] = field(default_factory=list)


async def run(cwd: Path, *args: str, timeout: float = 600) -> tuple[int, str]:
    """Run a command; return (exit code, stdout + stderr)."""
    # No controlling terminal: a tool asking for a password (osc, ssh) must fail, not read the TUI's keys.
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=cwd, env={**os.environ, **askpass.ssh_env()}, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, start_new_session=True,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        kill_tree(proc)
        logs.command_failed(args, 124, "timed out", cwd)
        return 124, f"{args[0]} timed out after {timeout:.0f}s"
    except asyncio.CancelledError:  # the backport was aborted
        kill_tree(proc)
        raise
    text = out.decode(errors="replace")
    if proc.returncode not in (0, 1):  # 1 is "no match" for git grep and friends
        logs.command_failed(args, proc.returncode, text, cwd)
    return proc.returncode, text


async def must(cwd: Path, *args: str, timeout: float = 600) -> str:
    code, out = await run(cwd, *args, timeout=timeout)
    if code != 0:
        detail = error_text(out) or f"exit {code}"
        if git_locked(out):
            detail = f"another git command is running in this repository; try again in a moment ({detail})"
        raise BackportError(f"{' '.join(args[:3])}: {detail}")
    return out


# git_sort (series_insert)

GIT_SORT_LOCK = STATE_DIR / "git-sort.lock"
# The ways a broken ~/.cache/git-sort shows: an empty or half-written database, or one git_sort can't open.
BROKEN_CACHE_RE = re.compile(r"CUnsupported|no such table|dbm\.(?:\w+\.)?error|database disk image is malformed")


def git_sort_cache(env: dict | None = None) -> Path:
    """Where git_sort keeps its cache: $XDG_CACHE_HOME/git-sort, else ~/.cache/git-sort."""
    base = (env or os.environ).get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "git-sort"


async def git_sort_guarded(call, cache: Path | None = None) -> tuple[int, str]:
    """Run a git_sort script through ``call()`` -> (code, output), one at a time across dashboards.

    A git_sort run that (re)builds the cache deletes it and starts over; another run reading it
    meanwhile fails, and an interrupted rebuild leaves an empty database that makes every later run
    fail ("no such table: Dict"). Such a broken cache is removed (git_sort builds it again) and the
    script runs once more.
    """
    while (fd := locks.try_lock(GIT_SORT_LOCK)) is None:  # polled, so an abort doesn't hang on it
        await asyncio.sleep(0.5)
    try:
        code, out = await call()
        if code != 0 and BROKEN_CACHE_RE.search(out):
            cache = cache or git_sort_cache()
            logs.log.warning("git_sort's cache %s is broken; removing it and trying again", cache)
            for path in (cache, *(cache.with_name(cache.name + s) for s in ("-shm", "-wal", ".db", ".dat",
                                                                          ".dir", ".bak"))):
                path.unlink(missing_ok=True)
            code, out = await call()
        return code, out
    finally:
        locks.release(fd)


# Patch text

def add_tags(patch: str, tags: list[str], signature: str = "") -> str:
    """Insert ``tags`` after the Subject header block and Acked-by before the first '---'."""
    lines = patch.split("\n")
    try:
        i = next(n for n, line in enumerate(lines) if line.startswith("Subject: "))
    except StopIteration:
        raise ValueError("patch has no Subject: header") from None
    while i + 1 < len(lines) and lines[i + 1].strip():  # continuation lines and other headers
        i += 1
    lines[i + 1:i + 1] = tags
    text = "\n".join(lines)
    if signature:
        head, sep, rest = text.partition("\n---\n")
        if sep:
            text = f"{head}\nAcked-by: {signature}{sep}{rest}"
    return text


def strip_diff(diff: str) -> str:
    """Normalize a diff for comparing two commits: drop index lines and hunk line numbers."""
    out = []
    for line in diff.splitlines():
        if line.startswith("index "):
            continue
        if line.startswith("@@ "):
            line = line.split(" @@", 1)[-1]
        out.append(line)
    return "\n".join(out)


def mainline_from_describe(described: str) -> str:
    """"v7.3-rc1~12^2^2~6" -> "v7.3-rc1"."""
    return re.split(r"[~^]", described.strip(), maxsplit=1)[0]


REPORT_LINES = 120
TRANSCRIPTS_KEPT = 50


def rapid_report(output: str, patch: str) -> list[str]:
    """The FAILED blocks from rapidquilt's output, ours first, capped for the log."""
    lines = [line for line in output.splitlines() if "is read-only; trying to patch anyway" not in line]
    blocks: list[list[str]] = []
    for line in lines:
        if line.startswith("Patch ") and line.rstrip().endswith("FAILED"):
            blocks.append([line])
        elif blocks and (line.startswith((" ", "\t")) or not line.strip()):
            blocks[-1].append(line)
        elif blocks and line.startswith("[ "):
            break
    blocks.sort(key=lambda b: patch not in b[0])
    report = [line for block in blocks for line in block]
    while report and not report[-1].strip():
        report.pop()
    if len(report) > REPORT_LINES:
        report = report[:REPORT_LINES] + [f"… {len(report) - REPORT_LINES} more lines in rapidquilt.log"]
    return report


def scratch_root(cfg: KernelConfig) -> Path:
    """scratch_dir with {user} filled in (the SUSE login, else the local one)."""
    return Path(cfg.scratch_dir.format(user=cfg.user or getpass.getuser())).expanduser()


def clean_all_scratch(cfg: KernelConfig) -> tuple[list[str], list[str]]:
    """Remove every branch's scratch directory: (removed, skipped because a backport is running)."""
    root = scratch_root(cfg)
    removed, skipped = [], []
    for branch_dir in sorted(p for p in root.glob("*") if p.is_dir()) if root.exists() else []:
        lock_path = Path(cfg.worktree_dir).expanduser() / f"{branch_dir.name}.lock"
        lock = locks.try_lock(lock_path) if lock_path.exists() else None
        if lock_path.exists() and lock is None:
            skipped.append(branch_dir.name)
            continue
        try:
            shutil.rmtree(branch_dir, ignore_errors=True)
            removed.append(branch_dir.name)
        finally:
            locks.release(lock)
    return removed, skipped


def safe_name(branch: str) -> str:
    return branch.replace("/", "_")


# Commits from a CVE

@dataclass
class CvePlan:
    cve: str
    refs: str  # "CVE-… bsc#…"
    commits: dict[str, str]  # branch -> sha, from check-kernel-fix
    check: CheckResult


def plan_from_check(cve: str, output: str) -> CvePlan:
    check = parse_check(output)
    refs = cve + (f" bsc#{check.bug}" if check.bug else "")
    return CvePlan(cve, refs, dict(check.commits), check)


# The backport run

class Backporter:
    def __init__(self, cfg: KernelConfig, branch: str, ui: Ui, refs: str = "git-fixes",
                 mainline: str = "", assume_yes: bool = False, fetch: bool = True,
                 ollama: OllamaConfig | None = None, transport=None):
        self.cfg = cfg
        self.branch = branch
        self.ui = ui
        self.refs = refs
        self.mainline = mainline
        self.assume_yes = assume_yes
        self.fetch = fetch
        self.work_branch = f"{branch}{cfg.branch_suffix}"
        self.linux = cfg.linux_path
        self.worktree: Path | None = None
        self.scratch = scratch_root(cfg) / safe_name(self.work_branch)
        self.signature = cfg.signature
        self.ollama = ollama  # the backport assistant, when a model is configured
        self.transport = transport  # for tests: a fake Ollama
        self._known: tuple[set[str], set[str]] | None = None
        self._siblings: dict[str, list[str]] = {}
        self.current: str | None = None  # patch inserted in the worktree, not committed yet
        self.current_sha = ""
        self.outcomes: list[Outcome] = []
        self._lock: int | None = None
        self.transcript_dir = STATE_DIR / "transcripts"
        self.last_transcript: Path | None = None
        self._warned_db = False

    @property
    def cve(self) -> str:
        return next((r for r in self.refs.split() if r.startswith("CVE-")), "")

    # Setup

    async def prepare(self) -> Path:
        repo = self.cfg.path
        if not (repo / ".git").exists():
            raise BackportError(f"{repo} is not a kernel-source checkout")
        if not (self.linux / ".git").exists() and not (self.linux / "HEAD").exists():
            raise BackportError(f"No upstream Linux clone at {self.linux or '(unset)'}: set linux_git or $LINUX_GIT")
        if not self.signature:
            name = (await run(repo, "git", "config", "user.name"))[1].strip()
            email = (await run(repo, "git", "config", "user.email"))[1].strip()
            self.signature = f"{name} <{email}>" if name and email else ""
        if self.fetch:
            self.ui.log("git fetch origin…", "dim")
            await askpass.ensure_ssh_agent(lambda text: self.ui.log(f"  {text}", "dim"))
            code, out = await run(repo, "git", "fetch", "--quiet", "origin", timeout=900)
            if code != 0:
                self.ui.log(f"fetch failed, using refs from the last fetch: {out.strip()[-200:]}", "yellow")
        origin = f"origin/{self.branch}"
        if (await run(repo, "git", "rev-parse", "--verify", "--quiet", f"refs/remotes/{origin}"))[0] != 0:
            raise BackportError(f"{origin} does not exist")

        lock_path = Path(self.cfg.worktree_dir).expanduser() / f"{safe_name(self.work_branch)}.lock"
        self._lock = locks.try_lock(lock_path)
        if self._lock is None:
            pid = locks.holder(lock_path)
            raise BackportError(f"Another dashboard{f' (pid {pid})' if pid else ''} is backporting to "
                                f"{self.work_branch} right now; wait for it to finish.")
        self.worktree = await self.find_or_create_worktree(repo, origin)
        await self.handle_dirty_worktree()
        behind = int((await must(self.worktree, "git", "rev-list", "--count", f"HEAD..{origin}")).strip())
        if behind:
            self.ui.log(f"{self.work_branch} is {behind} commits behind {origin}; rebasing…", "dim")
            await self.rebase_onto(origin)
        ahead = int((await must(self.worktree, "git", "rev-list", "--count", f"{origin}..HEAD")).strip())
        self.ui.log(f"Working in {self.worktree} on {self.work_branch} "
                    f"({ahead} commits ahead of {origin})", "dim")
        return self.worktree

    async def already_upstream(self, commit: str, origin: str) -> bool:
        """Is the commit's change already in ``origin`` (pushed and merged, perhaps in another form)?

        Its reverse applies there and it doesn't apply forward any more. Without context (-C0): the
        lines around it often moved since (other blacklist entries, patches in series.conf), and the
        lines kernel-source commits add (hashes, patch names, whole patch files) don't occur by chance.
        """
        diff = (await must(self.worktree, "git", "diff", "--binary", f"{commit}^", commit)).encode()
        if not diff.strip():
            return False
        index = self.scratch / "upstream-check.index"
        self.scratch.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "GIT_INDEX_FILE": str(index)}

        async def git(*args: str, stdin: bytes | None = None) -> int:
            proc = await asyncio.create_subprocess_exec(
                "git", *args, cwd=self.worktree, env=env, stdin=asyncio.subprocess.PIPE if stdin is not None
                else asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True)
            await proc.communicate(stdin)
            return proc.returncode

        try:
            if await git("read-tree", origin) != 0:
                return False
            reverse = await git("apply", "--cached", "--check", "-R", "-C0", stdin=diff)
            forward = await git("apply", "--cached", "--check", "-C0", stdin=diff)
            return reverse == 0 and forward != 0
        finally:
            index.unlink(missing_ok=True)

    async def rebase_onto(self, origin: str) -> None:
        """Bring the work branch up to ``origin``: commits whose change is already there (pushed and merged)
        are dropped, the others replayed on top. When that fails, the branch is left as it was."""
        before = (await must(self.worktree, "git", "rev-parse", "HEAD")).strip()
        local = (await must(self.worktree, "git", "rev-list", "--reverse", "--no-merges", f"{origin}..HEAD")).split()
        keep = []
        for commit in local:
            subject = (await must(self.worktree, "git", "log", "-1", "--format=%s", commit)).strip()
            if await self.already_upstream(commit, origin):
                self.ui.log(f"  {commit[:12]} {subject}: already in {origin}; dropped", "yellow")
            else:
                keep.append((commit, subject))
        await must(self.worktree, "git", "reset", "-q", "--hard", origin)
        for commit, subject in keep:
            code, out = await run(self.worktree, "git", "cherry-pick", "--empty=drop", commit)
            if code != 0:
                await run(self.worktree, "git", "cherry-pick", "--abort")
                await must(self.worktree, "git", "reset", "-q", "--hard", before)
                raise BackportError(
                    f"Rebasing {self.work_branch} onto {origin} failed at {commit[:12]} {subject} (left as it was):\n"
                    f"{out[-600:]}\nIf that change is already in {origin} in another form, drop the commit: "
                    f"git -C {self.worktree} rebase -i {origin}")

    async def handle_dirty_worktree(self) -> None:
        """Uncommitted changes (a patch kept for fixing, an interrupted run): view, reset or stop.

        Resetting is only offered in worktrees the dashboard created itself, never in a
        checkout of yours that happens to have the branch.
        """
        status = (await must(self.worktree, "git", "status", "--porcelain", "--untracked-files=normal")).rstrip()
        if not status:
            return
        message = f"{self.worktree} has uncommitted changes (a patch kept for fixing by hand, or an interrupted run)"
        own = self.worktree.resolve().is_relative_to(Path(self.cfg.worktree_dir).expanduser().resolve())
        if not own or self.assume_yes:
            raise BackportError(f"{message}. Commit or clean them first:\n{status}")
        self.ui.log(f"  {message}:", "yellow")
        for line in status.splitlines():
            self.ui.log(f"    {line}", "yellow")
        choices = [("v", "view the changes"), ("r", "reset the worktree (discards them)"), ("q", "quit")]
        while True:
            key = await self.ask("The work branch's worktree isn't clean", choices, "q")
            if key == "v":
                diff = (await run(self.worktree, "git", "diff", "HEAD"))[1]
                untracked = (await run(self.worktree, "git", "ls-files", "--others", "--exclude-standard"))[1]
                await self.ui.view("uncommitted changes", f"{status}\n\n{diff}"
                                   + (f"\nuntracked files:\n{untracked}" if untracked.strip() else ""))
                continue
            if key == "r":
                sure = await self.ask(f"Discard all uncommitted changes in {self.worktree}?",
                                         [("y", "yes, discard them"), ("n", "no")], "n")
                if sure != "y":
                    continue
                await must(self.worktree, "git", "reset", "-q", "--hard", "HEAD")
                await must(self.worktree, "git", "clean", "-q", "-f", "-d")
                self.ui.log("  The worktree was reset.", "dim")
                return
            raise BackportError(f"{message}. Commit or clean them first:\n{status}")

    async def find_or_create_worktree(self, repo: Path, origin: str) -> Path:
        listing = await must(repo, "git", "worktree", "list", "--porcelain")
        path = None
        for block in listing.split("\n\n"):
            fields_ = dict(line.split(" ", 1) for line in block.splitlines() if " " in line)
            if fields_.get("branch") == f"refs/heads/{self.work_branch}":
                path = Path(fields_["worktree"])
        if path:
            return path
        if (await run(repo, "git", "rev-parse", "--verify", "--quiet", f"refs/heads/{self.work_branch}"))[0] != 0:
            self.ui.log(f"Creating {self.work_branch} from {origin}", "dim")
            await must(repo, "git", "branch", "--no-track", self.work_branch, origin)
        path = Path(self.cfg.worktree_dir).expanduser() / safe_name(self.work_branch)
        if path.exists():
            raise BackportError(f"{path} exists but is not the worktree of {self.work_branch}")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.ui.log(f"Creating worktree {path}", "dim")
        await must(repo, "git", "worktree", "add", "--quiet", str(path), self.work_branch)
        return path

    # Per-commit checks

    async def resolve(self, ref: str) -> tuple[str, str]:
        code, out = await run(self.linux, "git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if code != 0:
            raise ValueError(f"{ref} is not a commit in {self.linux}")
        sha = out.strip()
        subject = (await must(self.linux, "git", "log", "-1", "--format=%s", sha)).strip()
        return sha, subject

    async def already_backported(self, sha: str) -> list[str]:
        code, out = await run(self.worktree, "git", "grep", "-l", "-i", "-E",
                              rf"^(Git-commit|Alt-commit|No-fix): *{sha}", "--", "patches.*")
        return out.split() if code == 0 else []

    async def siblings(self, sha: str) -> list[str]:
        """Other upstream commits carrying the same change.

        From scripts/alt-commits/alt-lookup (cherry-pick tags, identical patch-ids, same
        subject and author date), plus this commit's own "(cherry picked from ...)" lines.
        """
        if sha not in self._siblings:
            found: list[str] = []
            tool = self.cfg.path / "scripts" / "alt-commits" / "alt-lookup"
            if tool.exists():
                db = self.cfg.path / ".git" / "alt-commits.db"
                if not db.exists() and not self.cfg.alt_scan and not self._warned_db:
                    self._warned_db = True
                    self.ui.log(f"  (alt-lookup has no database yet; run {tool.parent}/alt-scan once to build it)",
                                "yellow")
                args = [str(tool), sha] + ([] if self.cfg.alt_scan else ["--no-scan"])
                # It must run in the main checkout: its database is in that .git directory.
                proc = await asyncio.create_subprocess_exec(
                    *args, cwd=self.cfg.path, env={**os.environ, **askpass.ssh_env(), "LINUX_GIT": str(self.linux)},
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True)
                out, _ = await proc.communicate()
                found = re.findall(r"^([0-9a-f]{40})$", out.decode(errors="replace"), re.M)
            message = (await run(self.linux, "git", "log", "-1", "--format=%b", sha))[1]
            found += re.findall(r"\(cherry picked from commit ([0-9a-f]{12,40})\)", message)
            self._siblings[sha] = [s for s in dict.fromkeys(found) if not sha.startswith(s)]
        return self._siblings[sha]

    async def backported_sibling(self, sha: str) -> tuple[str, str] | None:
        """(sibling sha, SUSE patch or "blacklist.conf") when SUSE has the same change under another hash."""
        for other in await self.siblings(sha):
            if files := await self.already_backported(other):
                return other, files[0]
            if self.blacklisted(other):
                return other, "blacklist.conf"
        return None

    def blacklisted(self, sha: str) -> str:
        path = self.worktree / "blacklist.conf"
        for line in path.read_text().splitlines() if path.exists() else []:
            if line.startswith(sha):
                return line
        return ""

    def kernel_version(self) -> str:
        text = (self.worktree / "rpm" / "config.sh").read_text()
        m = re.search(r"^SRCVERSION=(\S+)", text, re.M)
        return m.group(1) if m else ""

    async def in_base_kernel(self, sha: str) -> bool:
        version = self.kernel_version()
        if not version:
            return False
        code, _ = await run(self.linux, "git", "merge-base", "--is-ancestor", sha, f"v{version}")
        return code == 0

    async def mainline_tag(self, sha: str) -> str:
        if self.mainline:
            return self.mainline
        # Mainline releases only: a clone with stable tags (v6.12.3) must not give those.
        code, out = await run(self.linux, "git", "describe", "--contains", "--match", "v[0-9]*",
                              "--exclude", "v[0-9]*.[0-9]*.[0-9]*", sha)
        return mainline_from_describe(out) if code == 0 and out.strip() else ""

    async def make_patch(self, sha: str, mainline: str) -> str:
        """Write the tagged patch into patches.suse/ and return its name there."""
        tmp = self.scratch / "format-patch"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        out = await must(self.linux, "git", "format-patch", "--no-renames", "--keep-subject", "-1", "-o", str(tmp), sha)
        produced = Path(out.strip().splitlines()[-1])
        name = re.sub(r"^\d{4}-", "", produced.name)
        unique, n = name, 1
        while (self.worktree / "patches.suse" / unique).exists():
            unique, n = f"{n:04d}-{name}", n + 1
        tags = [f"Git-commit: {sha}", f"Patch-mainline: {mainline}", f"References: {self.refs}"]
        (self.worktree / "patches.suse" / unique).write_text(add_tags(produced.read_text(), tags, self.signature))
        shutil.rmtree(tmp, ignore_errors=True)
        return unique

    async def undo(self, name: str) -> None:
        (self.worktree / "patches.suse" / name).unlink(missing_ok=True)
        await run(self.worktree, "git", "restore", "series.conf")

    async def sequence(self, stop_before: str = "", rapid: bool = False,
                       into: Path | None = None, fuzz: int = 0) -> tuple[int, str, Path | None]:
        """Run sequence-patch (--rapid or --fast) into the scratch dir (or ``into``); returns (code, output, tree)."""
        into = into or self.scratch
        into.mkdir(parents=True, exist_ok=True)
        # Keep the unpacked vanilla tree (*.orig) between runs; it takes the longest to create.
        for old in into.glob("linux-*"):
            if old.is_dir() and not old.name.endswith(".orig"):
                shutil.rmtree(old, ignore_errors=True)
        args = ["./scripts/sequence-patch", "--rapid" if rapid else "--fast", f"--dir={into}"]
        if fuzz:
            args.append(f"--fuzz={fuzz}")
        if stop_before:
            args.append(stop_before)
        code, out = await run(self.worktree, *args, timeout=1800)
        m = re.search(r"^\[ Tree: (\S+) \]", out, re.M)
        return code, out, Path(m.group(1)) if m else None

    async def check_applies(self, name: str) -> ApplyCheck:
        self.ui.log("  checking it applies…", "dim")
        if self.cfg.rapid and shutil.which("rapidquilt"):
            return await self.check_applies_rapid(name)
        return await self.check_applies_fast(name)

    async def check_applies_rapid(self, name: str) -> ApplyCheck:
        """One rapidquilt run over the whole series; it names failing patches and explains each hunk."""
        patch = f"patches.suse/{name}"
        code, out, _ = await self.sequence(rapid=True)
        (self.scratch / "rapidquilt.log").write_text(out)
        if code == 0:
            return ApplyCheck(True, True)
        report = rapid_report(out, patch)
        failed = re.findall(r"^Patch (\S+) FAILED", out, re.M)
        if patch in failed:
            return ApplyCheck(False, False, report)
        if failed:
            return ApplyCheck(False, True, ["The patch applies, but a later patch then fails (needs a refresh):",
                                            *report])
        return ApplyCheck(False, False, ["sequence-patch failed:", *out.splitlines()[-8:]])

    async def check_applies_fast(self, name: str) -> ApplyCheck:
        """Without rapidquilt: sequence up to the patch, dry-run it with patch(1), then sequence everything."""
        patch = f"patches.suse/{name}"
        code, out, tree = await self.sequence(stop_before=patch)
        if code != 0 or tree is None:
            return ApplyCheck(False, False, ["The series doesn't apply even without this patch:", *out.splitlines()[-5:]])
        # --force: never treat the patch as reversed, so an already applied one shows as FAILED.
        # -F0: no fuzz, as sequence-patch (patch(1) would allow 2 and call a patch that needs fuzz fine).
        code, out = await run(tree, "patch", "-p1", "--dry-run", "--force", "-F0", "-i", str(self.worktree / patch))
        hunks = [line for line in out.splitlines() if "FAILED" in line or "succeeded" in line
                 or line.startswith(("checking file", "Reversed"))]
        if code != 0:
            return ApplyCheck(False, False, hunks or out.splitlines()[-5:])
        code, out, tree = await self.sequence()
        if code == 0:
            return ApplyCheck(True, True, hunks)
        # The new patch is fine but something after it no longer applies.
        m = re.search(r"^Logfile: (\S+)", out, re.M)
        log = Path(m.group(1)) if m else None
        failed = []
        if log and log.exists():
            failed = [line for line in log.read_text(errors="replace").splitlines() if "FAILED" in line]
        return ApplyCheck(False, True, ["The patch applies, but a later patch then fails (needs a refresh):",
                                        *(failed or out.splitlines()[-5:])])

    async def applies_with_fuzz(self, name: str) -> bool:
        """Does the patch, which fails as it is, apply with fuzz (only its context differs)?"""
        patch = f"patches.suse/{name}"
        if self.cfg.rapid and shutil.which("rapidquilt"):
            code, out, _ = await self.sequence(rapid=True, fuzz=FUZZ)
            return code == 0 or (bool(re.search(r"^Patch \S+ FAILED", out, re.M))
                                 and not re.search(rf"^Patch {re.escape(patch)} FAILED", out, re.M))
        code, out, tree = await self.sequence(stop_before=patch)
        if code != 0 or tree is None:
            return False
        code, _ = await run(tree, "patch", "-p1", "--dry-run", "--force", f"-F{FUZZ}", "-i", str(self.worktree / patch))
        return code == 0

    async def refreshed_patch(self, name: str) -> tuple[str, list[str]]:
        """The patch made again from what applying it with fuzz does: (new text, patch(1)'s fuzz/offset lines).

        The tree is sequenced up to the patches before it; the files it touches are saved, the patch is
        applied with fuzz, and git diff of before and after replaces the old diff (the header stays).
        """
        from dashboard.backport_ai import split_patch

        patch = f"patches.suse/{name}"
        path = self.worktree / patch
        text = path.read_text(errors="replace")
        header, _ = split_patch(text)
        paths = sorted({p for m in re.finditer(r"^diff --git a/(\S+) b/(\S+)", text, re.M) for p in m.groups()})
        code, out, tree = await self.sequence(stop_before=patch)
        if code != 0 or tree is None:
            raise BackportError(f"the patches before it don't apply: {out.strip().splitlines()[-1:] or code}")
        root = self.scratch / "fuzz-refresh"
        shutil.rmtree(root, ignore_errors=True)

        def snapshot(side: str) -> None:
            (root / side).mkdir(parents=True, exist_ok=True)
            for p in paths:
                if (tree / p).is_file():
                    (root / side / p).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(tree / p, root / side / p)

        snapshot("a")
        code, out = await run(tree, "patch", "-p1", f"-F{FUZZ}", "--force", "--no-backup-if-mismatch", "-i", str(path))
        if code != 0:
            raise BackportError("it doesn't apply even with fuzz: "
                                + "; ".join(line for line in out.splitlines() if "FAILED" in line)[:300])
        snapshot("b")
        code, diff = await run(root, "git", "diff", "--no-index", "--no-color", "--no-ext-diff", "--src-prefix=",
                               "--dst-prefix=", "a", "b")
        if code not in (0, 1) or not diff.strip():
            raise BackportError(f"git diff of the result failed: {diff.strip()[-200:] or 'no changes'}")
        fuzzed = [line for line in out.splitlines() if "fuzz" in line or "offset" in line]
        return header + diff, fuzzed

    async def fuzz_refresh(self, name: str, sha: str, subject: str) -> Outcome | None:
        """Refresh the patch's context (it applies with fuzz), then check, compile and offer to commit it."""
        path = self.worktree / "patches.suse" / name
        original = path.read_text(errors="replace")
        self.ui.log("  refreshing it: applying it with fuzz after the patches before it, and making it again…", "dim")
        try:
            text, fuzzed = await self.refreshed_patch(name)
        except BackportError as exc:
            self.ui.log(f"  Couldn't refresh it: {exc}", "bold red")
            return None
        for line in fuzzed:
            self.ui.log(f"    {line}", "yellow")
        path.write_text(text)
        return await self.hand_edit(name, sha, subject, original, note="context refreshed with fuzz",
                                    edit_first=False, who="The refreshed patch")

    async def find_alt_commit(self, sha: str, subject: str) -> tuple[str, str] | None:
        """An existing patch with the same subject and identical diff: (its file, its Git-commit)."""
        # git grep can't match whole lines, so find candidates and check the line here.
        code, out = await run(self.worktree, "git", "grep", "-l", "-F", "-e", f"Subject: {subject}", "--", "patches.suse")
        if code != 0:
            return None
        wanted = {f"Subject: {subject}", f"Subject: [PATCH] {subject}"}
        ours = strip_diff((await run(self.linux, "git", "diff", f"{sha}~1", sha))[1])
        for path in out.split():
            text = (self.worktree / path).read_text(errors="replace")
            if not wanted.intersection(text.splitlines()):
                continue
            m = re.search(r"^Git-commit: *([0-9a-f]{40})", text, re.M)
            if not m or m.group(1) == sha:
                continue
            code, theirs = await run(self.linux, "git", "diff", f"{m.group(1)}~1", m.group(1))
            if code == 0 and strip_diff(theirs) == ours:
                return path, m.group(1)
        return None

    # Actions

    async def commit_patch(self, name: str) -> None:
        await must(self.worktree, "git", "add", f"patches.suse/{name}")
        await must(self.worktree, "./scripts/log", "--no-edit")

    async def blacklist(self, sha: str, subject: str) -> str:
        if self.assume_yes:
            reason = "not applicable"
        else:
            choices = [(str(i), r) for i, r in enumerate(BLACKLIST_REASONS, 1)] + [("o", "other…")]
            reason = ""
            while not reason:  # "other" with no text (or Esc) goes back to the list
                key = await self.ask(f"Blacklist reason for {sha[:12]}", choices, "3")
                reason = (await self.text("Reason:")).strip() if key == "o" else BLACKLIST_REASONS[int(key) - 1]
        reason = f"{self.cve} {reason}".strip() if self.refs != "git-fixes" else reason
        path = self.worktree / "blacklist.conf"
        text = path.read_text()
        if text and not text.endswith("\n"):
            text += "\n"
        path.write_text(f"{text}{sha} # {reason}\n")
        await must(self.worktree, "git", "commit", "-q", "-m", f"blacklist.conf: {self.refs}", "--", "blacklist.conf")
        return reason

    async def use_alt_commit(self, path: str, sha: str) -> None:
        file = self.worktree / path
        text = file.read_text()
        file.write_text(re.sub(r"^(Git-commit: *[0-9a-f]{40})$", rf"\1\nAlt-commit: {sha}", text, count=1, flags=re.M))
        refs = f" ({self.refs})" if self.refs else ""
        await must(self.worktree, "git", "add", path)
        await must(self.worktree, "git", "commit", "-q", "-m", f"Refresh {path}{refs}\n\nAlt-commit", "--", path)

    async def view(self, sha: str, name: str = "") -> None:
        async def make(context: int = 3) -> str:
            text = (await run(self.linux, "git", "show", "--stat", "-p", f"-U{context}", sha))[1]
            if name:
                text = f"=== patches.suse/{name} (as it would be committed)\n" \
                       f"{(self.worktree / 'patches.suse' / name).read_text(errors='replace')}\n\n=== upstream\n{text}"
            return text

        await self.ui.view(f"{sha[:12]}", await make(), remake=make, sha=sha, linux=self.linux)

    # Driving it

    # Questions, with a way out

    async def ask(self, question: str, choices: list[tuple[str, str]], default: str) -> str:
        """Ask via the UI; Esc (ABORT) offers to abort the whole backport, else asks again."""
        while True:
            key = await self.ui.ask(question, choices, default)
            if key != ABORT:
                return key
            sure = await self.ui.ask("Abort the backport? The patch being worked on is undone; commits "
                                     "already made stay.", [("n", "no, go back"), ("y", "yes, abort")], "n")
            if sure == "y":
                raise BackportAborted("aborted")

    async def text(self, question: str) -> str:
        answer = await self.ui.text(question)
        return "" if answer in (None, ABORT) else answer

    async def prompt(self, question: str) -> str:
        ask = getattr(self.ui, "prompt", None) or self.ui.text  # UIs without an inline prompt
        answer = await ask(question)
        return "" if answer in (None, ABORT) else answer

    async def undo_current(self) -> None:
        """Take the patch being worked on (inserted, not committed) back out of the worktree."""
        name, self.current = self.current, None
        if name and self.worktree is not None:
            await self.undo(name)

    async def backport(self, refs_or_shas: list[str]) -> list[Outcome]:
        try:
            return await self._backport(refs_or_shas)
        except BackportAborted:
            await self.undo_current()
            self.ui.log("\nAborted. The patch being worked on was undone; commits made before stay.", "bold yellow")
            return self.outcomes + [Outcome(self.current_sha, "", "aborted")]
        except asyncio.CancelledError:  # stopped from outside (Esc while busy, Ctrl-C)
            await self.undo_current()
            raise
        finally:
            self.close()  # the branch is free again, however the run ended
            self.clean_scratch()

    def clean_scratch(self) -> None:
        """Free the RAM (scratch is usually tmpfs) that the next run doesn't need.

        Kept: the unpacked vanilla tree (*.orig, slow to recreate) and the build directory
        (incremental compiles). Gone: expanded trees, the before-tree, the assistant's copies.
        """
        for tree in self.scratch.glob("linux-*"):
            if tree.is_dir() and not tree.name.endswith(".orig"):
                shutil.rmtree(tree, ignore_errors=True)
        for name in ("before", "assistant", "side-by-side", "format-patch"):
            shutil.rmtree(self.scratch / name, ignore_errors=True)

    async def _backport(self, refs_or_shas: list[str]) -> list[Outcome]:
        if self.worktree is None or self._lock is None:
            await self.prepare()
        outcomes: list[Outcome] = []
        self.outcomes = outcomes
        queue = list(refs_or_shas)
        done = 0
        while queue:
            ref = queue.pop(0)
            done += 1
            self.ui.log(f"\n({done}/{done + len(queue)}) {ref}", "bold")
            self.current_sha = ref
            outcome = await self.one(ref)
            self.current = None  # whatever happened to the patch was deliberate
            outcomes.append(outcome)
            style = {"committed": "bold green", "alt-commit": "bold green", "blacklisted": "yellow",
                     "kept": "bold yellow", "failed": "bold red", "adapted": "bold green"}.get(outcome.result, "dim")
            self.ui.log(f"  → {outcome.result}{f': {outcome.detail}' if outcome.detail else ''}", style)
            if outcome.result == "prerequisites":
                # Them first (oldest first), then this commit again.
                queue[:0] = [*outcome.detail.split(), outcome.sha]
                self._known = None
            elif outcome.result in ("committed", "adapted", "blacklisted", "alt-commit"):
                self._known = None
            if outcome.result in ("kept", "aborted"):
                if queue:
                    self.ui.log(f"  Stopping here; {len(queue)} commit(s) not processed.", "yellow")
                break
        return outcomes

    async def one(self, ref: str) -> Outcome:
        try:
            sha, subject = await self.resolve(ref)
        except ValueError as exc:
            return Outcome(ref, "", "failed", str(exc))
        self.ui.log(f"  {sha[:12]} {subject}")
        if files := await self.already_backported(sha):
            return Outcome(sha, subject, "already", f"in {files[0]}")
        if found := await self.backported_sibling(sha):
            # The same fix reached mainline twice (e.g. via -next and -fixes); SUSE has the other one.
            source, path = found
            if path == "blacklist.conf":
                return Outcome(sha, subject, "already", f"its sibling {source[:12]} is blacklisted")
            self.ui.log(f"  It is a sibling (cherry-pick/duplicate) of {source[:12]}, which SUSE has in {path}.",
                        "green")
            key = "u" if self.assume_yes else await self.ask(
                f"Add {sha[:12]} as Alt-commit to that patch?", [("u", "add Alt-commit"), ("s", "skip")], "u")
            if key == "u":
                await self.use_alt_commit(path, sha)
                return Outcome(sha, subject, "alt-commit", f"{path} (sibling of {source[:12]})")
            return Outcome(sha, subject, "already", f"sibling of {source[:12]} in {path}")
        if line := self.blacklisted(sha):
            return Outcome(sha, subject, "already", f"blacklisted: {line}")
        if await self.in_base_kernel(sha):
            return Outcome(sha, subject, "already", f"part of v{self.kernel_version()}")
        mainline = await self.mainline_tag(sha)
        if not mainline:
            return Outcome(sha, subject, "failed", "not in any mainline tag yet; give the Patch-mainline value")

        name = await self.make_patch(sha, mainline)
        self.current = name  # undone if the run is aborted from here on
        code, out = await git_sort_guarded(
            lambda: run(self.worktree, "./scripts/git_sort/series_insert", f"patches.suse/{name}"))
        if code != 0:
            await self.undo(name)
            return Outcome(sha, subject, "failed", f"series_insert: {out.strip()[-300:]}")

        check = await self.check_applies(name)
        for line in check.report:
            self.ui.log(f"    {line}", "green" if check.applies else "red" if "FAILED" in line else "")

        helper = None
        compile_errors: list[str] = []
        if check.applies:
            self.ui.log("  The patch applies without changes.", "green")
            choices = [("y", "backport"), ("v", "view"), ("b", "blacklist"), ("s", "skip"), ("a", "abort")]
            default = "y"
            # Applying isn't building: the new code may use what this kernel doesn't have.
            helper = await self.helper_for(name, sha, [])
            if helper and helper["missing"]:
                self.ui.log("  But it uses things the SUSE tree lacks; it likely needs the commits above first.",
                            "yellow")
                choices.insert(0, ("p", "backport prerequisites first"))
                default = "p"
            if self.cfg.compile:
                from dashboard.backport_ai import split_patch

                _, files = split_patch((self.worktree / "patches.suse" / name).read_text(errors="replace"))
                ok, compile_errors = await self.compile_files([f.path for f in files])
                if ok:
                    self.ui.log("  It compiles.", "green")
                else:
                    self.ui.log("  It applies but doesn't compile:", "bold red")
                    for line in compile_errors:
                        self.ui.log(f"    {line}", "red")
                    choices = [("y" if k == "y" else k, "commit anyway" if k == "y" else label)
                               for k, label in choices]
                    at = 1 if helper and helper["missing"] else 0
                    choices[at:at] = [("e", "edit by hand"), ("k", "keep in the worktree for later")]
                    if helper and self.ollama and self.ollama.assistant_model and not self.assume_yes:
                        choices.insert(choices.index(("e", "edit by hand")), ("i", "AI adapt"))
                    default = "p" if helper and helper["missing"] else "e"
        else:
            if not check.own_ok and (alt := await self.find_alt_commit(sha, subject)):
                path, other = alt
                self.ui.log(f"  {path} has the identical change from {other[:12]}.", "green")
                key = "u" if self.assume_yes else await self.ask(
                    "Add it as Alt-commit to that patch?", [("u", "use Alt-commit"), ("s", "skip")], "u")
                await self.undo(name)
                if key == "u":
                    await self.use_alt_commit(path, sha)
                    return Outcome(sha, subject, "alt-commit", path)
                return Outcome(sha, subject, "skipped")
            choices = [("e", "edit by hand"), ("k", "keep in the worktree for later"), ("v", "view"),
                       ("b", "blacklist"), ("s", "skip"), ("a", "abort")]
            default = "e"
            if not check.own_ok and not self.assume_yes:
                fuzzy = await self.applies_with_fuzz(name)
                if fuzzy:
                    self.ui.log("  It applies with fuzz: only its context differs, so refreshing it should do.",
                                "yellow")
                helper = await self.helper_for(name, sha, check.report)
                if helper and helper["missing"]:
                    choices.insert(0, ("p", "backport prerequisites first"))
                    default = "p"
                if helper and self.ollama and self.ollama.assistant_model:
                    choices.insert(1 if helper["missing"] else 0, ("i", "AI adapt"))
                if fuzzy:  # only the context differs: that beats prerequisites found from the context
                    choices.insert(0, ("f", "refresh with fuzz"))
                    default = "f"

        while True:
            if self.assume_yes:
                key = "y" if check.applies and not compile_errors else "s"
            else:
                key = await self.ask(f"{sha[:12]} {subject}", choices, default)
            if key == "v":
                await self.view(sha, name)
                continue
            if key == "e":
                patch_path = self.worktree / "patches.suse" / name
                outcome = await self.hand_edit(name, sha, subject, patch_path.read_text(errors="replace"))
                if outcome:
                    return outcome
                continue  # edits discarded: back to the menu
            if key == "f":
                outcome = await self.fuzz_refresh(name, sha, subject)
                if outcome:
                    return outcome
                continue  # discarded or failed: back to the menu
            if key == "i":
                previous = ("The upstream patch applies but doesn't compile:\n" + "\n".join(compile_errors)
                            if compile_errors else "")
                outcome = await self.ai_adapt(helper, name, sha, subject, previous=previous)
                if outcome:
                    return outcome
                continue  # discarded or gave up: back to the menu
            break

        if key == "p":
            await self.undo(name)
            shas = [p.sha for p in helper["missing"]]
            return Outcome(sha, subject, "prerequisites", " ".join(shas))

        if key == "y":
            try:
                await self.commit_patch(name)
            except BackportError as exc:
                return Outcome(sha, subject, "kept", f"commit failed, left in the worktree: {exc}")
            return Outcome(sha, subject, "committed", f"patches.suse/{name}")
        if key == "k":
            return Outcome(sha, subject, "kept",
                           f"patches.suse/{name} is in series.conf in {self.worktree}; fix it, then commit "
                           "with ./scripts/log")
        await self.undo(name)
        if key == "b":
            reason = await self.blacklist(sha, subject)
            return Outcome(sha, subject, "blacklisted", reason)
        if key == "a":
            return Outcome(sha, subject, "aborted")
        return Outcome(sha, subject, "skipped", "" if check.applies else "doesn't apply")

    # The assistant for patches that don't apply

    async def known_commits(self) -> tuple[set[str], set[str]]:
        """(backported, blacklisted) upstream shas of the work branch."""
        if self._known is None:
            _, out = await run(self.worktree, "git", "grep", "-h", "-i", "-E", "^(Git-commit|Alt-commit|No-fix):",
                               "--", "patches.*")
            backported = {m.group(1) for m in re.finditer(r"([0-9a-f]{40})", out)}
            text = (self.worktree / "blacklist.conf").read_text(errors="replace")
            blacklisted = set(re.findall(r"^([0-9a-f]{40})", text, re.M))
            self._known = (backported, blacklisted)
        return self._known

    async def helper_for(self, name: str, sha: str, report: list[str]) -> dict | None:
        """Build the before-tree and the workspace, and look for missing prerequisites."""
        from dashboard import backport_ai  # imported here: backport_ai uses this module's run()

        patch = f"patches.suse/{name}"
        rapid = self.cfg.rapid and bool(shutil.which("rapidquilt"))
        self.ui.log("  looking for missing prerequisites…" if report else "  checking what it uses…", "dim")
        code, out, tree = await self.sequence(stop_before=patch, rapid=rapid, into=self.scratch / "before")
        if code != 0 or tree is None:
            self.ui.log("  (couldn't build the tree before this patch)", "yellow")
            return None
        text = (self.worktree / patch).read_text(errors="replace")
        ws = await backport_ai.prepare_workspace(tree, self.scratch / "assistant", self.linux, sha,
                                                 self.kernel_version(), self.worktree, text, report)
        backported, blacklisted = await self.known_commits()
        prerequisites = await backport_ai.find_prerequisites(ws, backported, blacklisted, log=self.ui.log)
        for p in prerequisites:
            # SUSE may have it under a sibling hash.
            if p.status == "missing" and (found := await self.backported_sibling(p.sha)):
                p.status = f"backported as {found[0][:12]}"
        for p in prerequisites:
            style = "yellow" if p.status == "missing" else "dim"
            self.ui.log(f"    prerequisite? {p.sha[:12]} [{p.status}] {p.subject}  ({p.because[:60]})", style)
        if not prerequisites and report:
            self.ui.log("    no missing prerequisite found for the failed hunks", "dim")
        return {"ws": ws, "original": text, "prerequisites": prerequisites,
                "missing": [p for p in prerequisites if p.status == "missing"]}

    async def ai_adapt(self, helper: dict, name: str, sha: str, subject: str, hint: str = "",
                       previous: str = "") -> Outcome | None:
        """Let the model adapt the failed hunks; None when the user discards or the model gives up."""
        from dashboard import backport_ai

        ws, original = helper["ws"], helper["original"]
        b0 = ws.work / "b0"
        if not b0.exists():
            shutil.copytree(ws.b, b0)
        patch_path = self.worktree / "patches.suse" / name
        message = (await run(self.linux, "git", "log", "-1", "--format=%b", sha))[1]
        backported, blacklisted = await self.known_commits()
        tools = backport_ai.CodeTools(ws, backported, blacklisted)
        user = self.cfg.user or getpass.getuser()
        state: dict = {}

        async def check(proposal) -> list[str]:
            shutil.rmtree(ws.b, ignore_errors=True)
            shutil.copytree(b0, ws.b)
            # No edits, only dropped hunks, is a valid answer: a deliberate partial backport. Without
            # either, the dropped-hunk check below says what's missing.
            if proposal.edits:
                problems = backport_ai.apply_edits(ws, proposal.edits)
                if problems:
                    return problems
            explained, problems = backport_ai.unexplained_drops(ws, proposal.dropped, proposal.edits)
            if problems:
                return problems
            state["dropped"] = explained
            state["adapted"] = sorted(backport_ai.adapted_hunks(ws, proposal.edits))
            text = await backport_ai.build_patch(ws, original, proposal.note, user)
            if "\ndiff --git " not in text:
                if explained:
                    return ["With these hunks dropped nothing of the fix is left. If it doesn't apply to this "
                            "kernel at all, call give_up and say why."]
                return ["These edits change nothing. If the fix is already in the SUSE code, call give_up and "
                        "say where; otherwise make the edits that apply the fix."]
            patch_path.write_text(text)
            result = await self.check_applies(name)
            if not result.applies:
                return ["The adapted patch still doesn't apply:", *result.report[:60]]
            if self.ollama.compile_check:
                ok, errors = await self.compile_check(ws)
                if not ok:
                    return ["It applies but doesn't compile:", *errors]
            state["text"] = text
            return []

        while True:
            self.ui.log(f"  asking {self.ollama.assistant_model} to adapt it (this can take a while)…", "bold")
            session = backport_ai.Session(self.ollama, tools, self.ui.log, self.transport,
                                          transcript=self.new_transcript(sha))
            first = backport_ai.brief(ws, subject, message, helper["prerequisites"], hint, previous)
            try:
                result = await session.run(first, check)
            except RuntimeError as exc:
                result = str(exc)
            except Exception as exc:  # a bug or odd model output must not end the whole run
                result = f"internal error {type(exc).__name__}: {exc} (transcript: {self.last_transcript})"
            if isinstance(result, str):
                patch_path.write_text(original)
                self.ui.log(f"  The assistant gave up: {result}", "yellow")
                if len(session.messages) > 2:  # it got as far as working on it
                    await self.describe(session, gave_up=True)
                    await self.ask_about(session)
                return None
            self.ui.log("  Adapted patch applies" + (" and compiles." if self.ollama.compile_check else "."),
                        "bold green")
            self.ui.log(f"    note: {result.note}")
            for e in result.edits:
                self.ui.log(f"    {e.get('file')}: {e.get('why', '')}")
            dropped = state.get("dropped", [])
            total = sum(len(v) for v in ws.failed.values())
            if adapted := state.get("adapted"):
                self.ui.log(f"  Adapted {len(adapted)} of {total} failed hunk(s): "
                            + ", ".join(f"{file} #{n}" for file, n in adapted), "green")
            if dropped:
                self.ui.log(f"  Dropped {len(dropped)} of {total} failed hunk(s); this is a partial backport:",
                            "bold yellow")
                for file, n, function, reason in dropped:
                    self.ui.log(f"    {file} #{n}{f' ({function})' if function else ''}: {reason}", "yellow")
            _, diff = await run(ws.work, "diff", "-u", str(ws.work / "upstream.patch"), str(patch_path))
            await self.describe(session)
            await self.ask_about(session)
            choices = [("c", "commit"), ("v", "view"), ("s", "side by side"), ("q", "ask about it"),
                       ("e", "edit by hand"), ("r", "retry with a hint"), ("d", "discard")]
            while True:
                key = await self.ask("Use the adapted patch?", choices, "v")
                if key == "q":
                    await self.ask_about(session)
                    continue
                if key == "s":
                    await self.side_by_side(ws, sha, patch_path)
                    continue
                if key == "e":
                    adapted = patch_path.read_text(errors="replace")
                    outcome = await self.hand_edit(name, sha, subject, adapted, f"adapted by AI: {result.note}")
                    if outcome:
                        return outcome
                    continue  # edits discarded: the AI's version is back
                if key != "v":
                    break
                dropped_text = "".join(f"{file} #{n} ({function}): {reason}\n"
                                       for file, n, function, reason in state.get("dropped", []))
                await self.ui.view(f"{sha[:12]} adapted",
                                   (f"=== dropped hunks\n{dropped_text}\n" if dropped_text else "")
                                   + f"=== change against the upstream patch\n{diff}\n\n=== adapted patch\n"
                                   f"{patch_path.read_text(errors='replace')}")
            if key == "c":
                try:
                    await self.commit_patch(name)
                except BackportError as exc:
                    return Outcome(sha, subject, "kept", f"commit failed, left in the worktree: {exc}")
                return Outcome(sha, subject, "adapted", f"patches.suse/{name}: {result.note}")
            if key == "r":
                hint = (await self.text("Hint for the next try:")).strip()
                continue
            patch_path.write_text(original)
            return None

    async def hand_edit(self, name: str, sha: str, subject: str, original: str,
                        note: str = "", edit_first: bool = True, who: str = "Your version") -> Outcome | None:
        """Edit the patch in the user's editor, check it again, and commit it, keep it or discard the edits.

        ``edit_first=False``: the patch was already changed (e.g. refreshed); check it before any editing.
        Returns the outcome, or None when the edits were discarded (``original`` is back).
        """
        path = self.worktree / "patches.suse" / name
        edit = edit_first
        while True:
            if edit:
                self.ui.log(f"  editing patches.suse/{name}…", "dim")
            if edit and not await self.ui.edit(path):
                self.ui.log("  No editor could be started: set editor in Settings (S), or $EDITOR.", "bold red")
                return Outcome(sha, subject, "kept", f"patches.suse/{name} is in series.conf in {self.worktree}; "
                               "fix it, then commit with ./scripts/log")
            edit = True  # "edit again" opens the editor
            check = await self.check_applies(name)
            for line in check.report:
                self.ui.log(f"    {line}", "green" if check.applies else "red" if "FAILED" in line else "")
            errors: list[str] = []
            if check.applies:
                self.ui.log(f"  {who} applies.", "green")
                if self.cfg.compile:
                    from dashboard.backport_ai import split_patch

                    _, files = split_patch(path.read_text(errors="replace"))
                    ok, errors = await self.compile_files([f.path for f in files])
                    self.ui.log("  It compiles." if ok else "  It doesn't compile:", "green" if ok else "bold red")
                    for line in errors:
                        self.ui.log(f"    {line}", "red")
            else:
                self.ui.log(f"  {who} doesn't apply yet.", "bold red")
            good = check.applies and not errors
            choices = ([("c", "commit" if good else "commit anyway")] if check.applies else []) + [
                ("e", "edit again" if edit_first else "edit by hand"), ("v", "view"),
                ("k", "keep in the worktree for later"), ("d", "discard my edits" if edit_first else "discard it")]
            while True:
                key = await self.ask(f"{sha[:12]} {'edited by hand' if edit_first else note}", choices,
                                     "c" if good else "e")
                if key != "v":
                    break
                await self.view(sha, name)
            if key == "e":
                continue
            if key == "c":
                try:
                    await self.commit_patch(name)
                except BackportError as exc:
                    return Outcome(sha, subject, "kept", f"commit failed, left in the worktree: {exc}")
                how = "edited by hand" + (f" ({note})" if note else "") if edit_first else note
                return Outcome(sha, subject, "committed", f"patches.suse/{name}, {how}")
            if key == "k":
                return Outcome(sha, subject, "kept", f"patches.suse/{name} is in series.conf in {self.worktree}; "
                               "fix it, then commit with ./scripts/log")
            path.write_text(original)
            self.ui.log("  Your edits were discarded." if edit_first else f"  {who} was discarded.", "yellow")
            return None

    async def side_by_side(self, ws, sha: str, patch_path: Path) -> None:
        """Compare the suggestion with the original, two columns, read-only.

        View 1 (the default) puts the upstream file with the fix next to the SUSE file with the
        adapted patch: does the result do what the fix does upstream?
        """
        views = [("1", "fix in both kernels: upstream with the fix | SUSE with the adapted patch"),
                 ("2", "patch vs patch: upstream patch | adapted patch"),
                 ("3", "what it does to SUSE: SUSE before | SUSE after"), ("b", "back")]
        key = await self.ask("Compare side by side", views, "1")
        if key == "b":
            return
        view = {"1": "fix", "2": "patches", "3": "suse"}[key]
        root = self.scratch / "side-by-side"
        shutil.rmtree(root, ignore_errors=True)
        if view == "patches":
            # The patch's own name (….patch): viewers pick their syntax highlighting by extension.
            name = patch_path.name if patch_path.suffix in (".patch", ".diff") else f"{patch_path.name}.patch"
            pairs = [(name, ws.work / "upstream.patch", patch_path)]
            sides = ("upstream", "adapted")
        else:
            pairs = [(f.path, None, None) for f in ws.files]
            sides = ("upstream-fix", "suse-adapted") if view == "fix" else ("suse-before", "suse-after")
        if len(pairs) > 1:
            files = [(str(i), path) for i, (path, _, _) in enumerate(pairs, 1)]
            key = await self.ask("Which file?", files + [("a", "all, one after another")], "1")
            if key != "a":
                pairs = [pairs[int(key) - 1]]
        for path, left_src, right_src in pairs:
            left, right = root / sides[0] / Path(path).name, root / sides[1] / Path(path).name
            if view != "patches":
                left, right = root / sides[0] / path, root / sides[1] / path
            for target in (left, right):
                target.parent.mkdir(parents=True, exist_ok=True)
            if view == "patches":
                left.write_text(left_src.read_text(errors="replace"))
                right.write_text(right_src.read_text(errors="replace"))
            elif view == "fix":
                code, text = await run(self.linux, "git", "show", f"{sha}:{path}")
                left.write_text(text if code == 0 else "")  # a file the adaptation added
                right.write_text((ws.b / path).read_text(errors="replace") if (ws.b / path).exists() else "")
            else:
                left.write_text((ws.a / path).read_text(errors="replace") if (ws.a / path).exists() else "")
                right.write_text((ws.b / path).read_text(errors="replace") if (ws.b / path).exists() else "")
            for target in (left, right):
                target.chmod(0o444)  # read-only: editing these doesn't change the patch
            await self.ui.compare(f"{path}: {sides[0]} | {sides[1]}", left, right)

    DESCRIBE = ("Describe what you did in this backport, for the engineer reviewing it: for each file, "
                "which hunks you adapted, how and why the SUSE code needed it; which hunks you dropped and "
                "why; and anything the engineer should check before committing. Be specific and concise.")
    DESCRIBE_GAVE_UP = ("Describe what you tried in this backport and why you gave up: what you found in the "
                        "SUSE code, what blocked the adaptation, and what doing it by hand would need "
                        "(prerequisites, rewrites, or why the fix isn't needed). Be specific and concise.")

    async def describe(self, session, gave_up: bool = False) -> None:
        """Always have the assistant explain its work, in its own conversation, before questions."""
        self.ui.log("  asking the assistant to describe what it did…", "dim")
        try:
            answer = await session.ask(self.DESCRIBE_GAVE_UP if gave_up else self.DESCRIBE)
        except Exception as exc:  # a failing server shouldn't end the backport
            self.ui.log(f"  (no description: {exc})", "yellow")
            return
        self.ui.log("")
        self.ui.log("  What the assistant did:", "bold")
        for line in answer.splitlines() or [""]:
            self.ui.log(f"  {line}", "cyan")

    async def ask_about(self, session) -> None:
        """Questions about the backport, answered in the assistant's own conversation."""
        while True:
            question = (await self.prompt("Ask about this backport (empty line to continue):")).strip()
            if not question:
                return
            self.ui.log(f"  you: {question}", "bold cyan")
            try:
                answer = await session.ask(question)
            except Exception as exc:  # a failing server shouldn't end the backport
                self.ui.log(f"  (no answer: {exc})", "yellow")
                return
            for line in answer.splitlines() or [""]:
                self.ui.log(f"  {line}", "cyan")

    async def compile_check(self, ws) -> tuple[bool, list[str]]:
        """Build the adapted patch's .c files; (ok, error lines)."""
        return await self.compile_files([f.path for f in ws.files if (ws.b / f.path).exists()])

    async def compile_files(self, paths: list[str]) -> tuple[bool, list[str]]:
        """Build the objects of ``paths`` (.c files) in the fully sequenced tree; (ok, error lines).

        Uses the config sequence-patch copies into the tree (config/x86_64/default) and a
        build directory kept between runs, so later builds only redo what changed.
        """
        objects = [p[:-2] + ".o" for p in paths if p.endswith(".c")]
        if not objects:
            return True, []
        trees = [t for t in self.scratch.glob("linux-*") if t.is_dir() and not t.name.endswith(".orig")]
        if not trees:
            return False, ["no sequenced tree to build in"]
        tree, build = trees[0], self.scratch / "build"
        build.mkdir(exist_ok=True)
        # Kbuild wants a clean source tree when building with O=.
        if (tree / ".config").exists():
            shutil.move(tree / ".config", build / ".config")
        self.ui.log(f"    compiling {', '.join(objects)}…", "dim")
        code, out = await run(tree, "make", f"O={build}", "olddefconfig", timeout=900)
        if code != 0:
            # A broken build setup says nothing about the patch; don't hold it against it.
            last = out.strip().splitlines()[-1] if out.strip() else f"exit {code}"
            self.ui.log(f"    (couldn't run the compile check: make olddefconfig failed: {last})", "yellow")
            return True, []
        jobs = f"-j{os.cpu_count() or 4}"
        code, out = await run(tree, "make", f"O={build}", jobs, *objects, timeout=3600)
        if code != 0 and "No rule to make target" in out and len(objects) > 1:
            # One object outside this config fails them all; build them one by one instead.
            results = [await run(tree, "make", f"O={build}", jobs, o, timeout=3600) for o in objects]
            built = [o for o, (c, text) in zip(objects, results) if "No rule to make target" not in text]
            failed = [(c, text) for c, text in results if c != 0 and "No rule to make target" not in text]
            if len(built) < len(objects):
                skipped = sorted(set(objects) - set(built))
                self.ui.log(f"    (not built in this configuration: {', '.join(skipped)})", "yellow")
            code, out = (failed[0] if failed else (0, ""))
        if code == 0:
            return True, []
        if "No rule to make target" in out:
            self.ui.log("    (not built in this configuration; skipping the compile check)", "yellow")
            return True, []
        prefix = f"{tree}/"
        errors = [line.replace(prefix, "") for line in out.splitlines()
                  if "error:" in line or "warning:" in line]
        return False, (errors or [line.replace(prefix, "") for line in out.splitlines()[-15:]])[:40]

    def new_transcript(self, sha: str) -> Path:
        """Where an assistant session's conversation is saved: on disk, kept after the run."""
        directory = self.transcript_dir
        directory.mkdir(parents=True, exist_ok=True)
        for old in sorted(directory.glob("*.json"))[:-TRANSCRIPTS_KEPT + 1 or None]:
            old.unlink(missing_ok=True)
        self.last_transcript = directory / f"{time.strftime('%Y%m%d-%H%M%S')}-{sha[:12]}.json"
        return self.last_transcript

    def close(self) -> None:
        """Let other dashboards work on this branch again."""
        locks.release(self._lock)
        self._lock = None

    async def summary(self) -> list[str]:
        origin = f"origin/{self.branch}"
        ahead = int((await must(self.worktree, "git", "rev-list", "--count", f"{origin}..HEAD")).strip())
        lines = [f"{self.work_branch} is {ahead} commits ahead of {origin}. Nothing was pushed."]
        if ahead:
            lines.append("To submit, push it yourself, e.g.:")
            lines.append(f"  git -C {self.cfg.path} push origin "
                         f"{self.work_branch}:users/{self.cfg.user}/{self.branch}/for-next")
        return lines


def viewer_command(viewer: str) -> list[str] | None:
    """The viewer as an argv, or None when it's unset or not installed."""
    argv = shlex.split(viewer or "")
    return argv if argv and shutil.which(argv[0]) else None


def diff_command(template: str, left: Path, right: Path) -> list[str] | None:
    """The side-by-side viewer for two files, from a template like "nvim -R -O {left} {right}"."""
    argv = shlex.split(template or "")
    if not argv or not shutil.which(argv[0]):
        return None
    if not any("{left}" in a or "{right}" in a for a in argv):
        argv += ["{left}", "{right}"]
    return [a.replace("{left}", str(left)).replace("{right}", str(right)) for a in argv]


def editor_command(template: str, path: Path) -> list[str] | None:
    """The editor for a file: ``template`` ("nvim", "emacs -nw {file}"), else $VISUAL, $EDITOR, nvim, vim, vi."""
    fallback = next((e for e in ("nvim", "vim", "vi") if shutil.which(e)), "vi")
    argv = shlex.split(template or os.environ.get("VISUAL") or os.environ.get("EDITOR") or fallback)
    if not argv or not shutil.which(argv[0]):
        return None
    if not any("{file}" in a for a in argv):
        argv.append("{file}")
    return [a.replace("{file}", str(path)) for a in argv]


def run_editor(argv: list[str]) -> bool:
    """Run the editor on the terminal; True if it ran (whatever it exits with: vim's :cq is fine)."""
    try:
        subprocess.run(argv)
        return True
    except OSError:
        return False


def run_command(argv: list[str]) -> bool:
    try:
        return subprocess.run(argv).returncode == 0
    except OSError:
        return False


def side_by_side_text(left: str, right: str, width: int = 160) -> str:
    """Both files as they are, in two columns (line n next to line n; nothing inserted to align
    them), for when there is no viewer."""
    a, b = left.splitlines(), right.splitlines()
    col = max(20, (width - 3) // 2)

    def cell(lines: list[str], i: int) -> str:
        text = lines[i].expandtabs(4) if i < len(lines) else ""
        return (text[:col - 1] + "…") if len(text) > col else text.ljust(col)

    return "\n".join(f"{cell(a, i)} │ {cell(b, i)}".rstrip() for i in range(max(len(a), len(b))))


def run_viewer(argv: list[str], text: str) -> bool:
    """Pipe ``text`` into the viewer (it reads keys from the terminal, like `tig < patch`)."""
    try:
        return subprocess.run(argv, input=text.encode()).returncode == 0
    except OSError:
        return False


async def read_line(prompt: str) -> str:
    """input() in a daemon thread: Ctrl-C can end the program while it waits (a pool thread
    would keep it alive until Enter)."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def deliver(fn, value) -> None:
        if not future.done():
            fn(value)

    def reader() -> None:
        try:
            line = input(prompt)
        except BaseException as exc:  # EOFError, KeyboardInterrupt
            result = (future.set_exception, exc)
        else:
            result = (future.set_result, line)
        try:
            loop.call_soon_threadsafe(deliver, *result)
        except RuntimeError:  # the loop is gone: the program is ending
            pass

    threading.Thread(target=reader, daemon=True).start()
    return await future


class ConsoleUi:
    """Terminal prompts for `dashboard backport`."""

    def __init__(self, viewer: str = "tig", diff_viewer: str = "", editor: str = ""):
        from rich.console import Console

        self.console = Console(highlight=False)
        self.viewer = viewer_command(viewer)
        self.diff_viewer = diff_viewer
        self.editor = editor

    def log(self, text: str, style: str = "") -> None:
        self.console.print(text, style=style or None, markup=False)

    async def ask(self, question: str, choices: list[tuple[str, str]], default: str) -> str:
        keys = {k for k, _ in choices}
        prompt = ", ".join(f"({k}) {label}" for k, label in choices)
        while True:
            answer = (await read_line(f"{question}\n  {prompt} [{default}] (Ctrl-C aborts): ")).strip().lower()
            answer = answer or default
            if answer in keys:
                return answer

    async def text(self, question: str) -> str:
        return await read_line(f"{question} ")

    async def prompt(self, question: str) -> str:
        return await read_line(f"{question} ")

    async def view(self, title: str, text: str, remake=None, sha: str = "", linux: Path | None = None) -> None:
        import pydoc

        if self.viewer and await asyncio.to_thread(run_viewer, self.viewer, text):
            return
        await asyncio.to_thread(pydoc.pager, text)

    async def edit(self, path: Path) -> bool:
        argv = editor_command(self.editor, path)
        return bool(argv) and await asyncio.to_thread(run_editor, argv)

    async def compare(self, title: str, left: Path, right: Path) -> None:
        import pydoc

        if (argv := diff_command(self.diff_viewer, left, right)) and await asyncio.to_thread(run_command, argv):
            return
        text = side_by_side_text(left.read_text(errors="replace"), right.read_text(errors="replace"),
                                 shutil.get_terminal_size().columns)
        await asyncio.to_thread(pydoc.pager, f"{title}\n\n{text}\n")

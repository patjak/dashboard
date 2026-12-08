"""Does an upstream commit apply to a kernel-source branch? (git-fixes and CVEs)

Each commit is tried alone, at its sorted place in the branch's full series, in a temporary worktree
in the scratch directory: one ``sequence-patch --rapid`` per branch, then a ``rapidquilt --dry-run``
per commit. rapidquilt's dry run of a whole series takes a fraction of a second and agrees with
sequence-patch, which is what backporting uses.
"""

from __future__ import annotations

import asyncio
import re
import shutil
from pathlib import Path

from dashboard.backport import git_sort_cache, git_sort_guarded, scratch_root
from dashboard.config import KernelConfig
from dashboard.sources import SourceError
from dashboard.sources.kernel import APPLIES, APPLIES_STYLES, error_text, run, run_full  # noqa: F401

TIMEOUT = 600
# The checks keep their own git_sort cache, so they never get in the way of yours (backports, commits).
CACHE_HOME = Path.home() / ".cache" / "dashboard"


def available() -> bool:
    return bool(shutil.which("rapidquilt"))


async def clean_checkout(cfg: KernelConfig) -> bool:
    """No uncommitted changes to tracked files in the kernel-source checkout."""
    return not (await run(cfg, "git", "status", "--porcelain", "--untracked-files=no")).strip()


FUZZ = 2  # patch(1)'s default


async def dry_run(cfg: KernelConfig, vanilla: Path, tree: Path, fuzz: int = 0) -> tuple[int, list[str]]:
    """rapidquilt over the whole series, nothing written: (exit code, patches that failed)."""
    code, out, err = await run_full(cfg, "rapidquilt", "push", "--all", "--dry-run", "--quiet", "--color", "never",
                                    "--fuzz", str(fuzz), "--directory", str(vanilla), "--patch-directory", str(tree),
                                    timeout=TIMEOUT)
    return code, re.findall(r"^Patch (\S+) FAILED", out + "\n" + err, re.M)


async def try_commits(cfg: KernelConfig, base: str, shas: list[str], scratch: str = "applytest",
                      progress=lambda done: None, tested=lambda sha, result: None) -> dict[str, str]:
    """{sha: "clean" | "fuzz" | "conflicts" | "breaks" | ""} for upstream ``shas`` on kernel-source commit ``base``.

    fuzz: doesn't apply as it is, but does with fuzz (only its context needs refreshing).
    ``progress(n)`` is called before the n-th commit is tried, ``tested(sha, result)`` after."""
    linux = str(cfg.linux_path)
    top = scratch_root(cfg) / scratch
    tree, out_dir = top / "kernel-source", top / "tree"
    results = dict.fromkeys(shas, "")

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
                   "--format=%x01%H%x00%s", f"--output={diffs}", *shas)
        names = {}
        for m in re.finditer(rb"^\x01([0-9a-f]{40})\x00([^\n]*)\n(.*?)(?=^\x01[0-9a-f]{40}\x00|\Z)",
                             diffs.read_bytes(), re.M | re.S):
            sha = m.group(1).decode()
            names[sha] = f"patches.suse/git-fix-{sha}.patch"
            # series_insert sorts by Git-commit; the mainline tag only has to be there.
            (tree / names[sha]).write_bytes(
                b"From: x <x@x>\nSubject: %s\nGit-commit: %s\nPatch-mainline: v6.13\nReferences: git-fixes\n\n---\n%s"
                % (m.group(2), m.group(1), m.group(3)))
        CACHE_HOME.mkdir(parents=True, exist_ok=True)

        async def insert() -> tuple[int, str]:
            code, out, err = await run_full(cfg, *in_tree, f"XDG_CACHE_HOME={CACHE_HOME}",
                                            "./scripts/git_sort/series_insert", *names.values(), timeout=TIMEOUT)
            return code, out + err

        code, out = await git_sort_guarded(insert, git_sort_cache({"XDG_CACHE_HOME": str(CACHE_HOME)}))
        if code != 0:
            raise SourceError(f"series_insert: {error_text(out[-600:]) or f'exit {code}'}")
        position = {p: n for n, p in enumerate(series)}
        ours, place, after = set(names.values()), {}, len(series)
        for name in reversed(re.findall(r"^\s*(?:[+-]\S+\s+)*(patches\.\S+)", (tree / "series.conf").read_text(), re.M)):
            if name in ours:
                place[name] = after
            else:
                after = position.get(name, after)

        for n, sha in enumerate(shas):
            progress(n)
            name = names.get(sha)
            if name not in place:
                continue
            at = place[name]
            (vanilla / "series").write_text("\n".join([*series[:at], name, *series[at:]]) + "\n")
            code, failed = await dry_run(cfg, vanilla, tree)
            if code == 0:
                results[sha] = "clean"
            elif name in failed:
                # Not as it is (the series needs fuzz 0): would it with fuzz, i.e. a context refresh away?
                code, failed = await dry_run(cfg, vanilla, tree, fuzz=FUZZ)
                results[sha] = "fuzz" if code == 0 else "conflicts" if name in failed or not failed else "breaks"
            else:
                results[sha] = "breaks" if failed else ""
            tested(sha, results[sha])
    finally:
        await clean_up()
    return results

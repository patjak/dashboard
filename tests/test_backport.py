import asyncio
import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest

from dashboard import backport, backport_ai, locks
from dashboard.config import KernelConfig, OllamaConfig

SAMPLE = """\
From abc Mon Sep 17 00:00:00 2001
From: Dev <dev@example.com>
Date: Sun, 23 Aug 2026 15:22:54 -0500
Subject: [PATCH] drm/foo: fix a thing
 that wraps

Body text.

Signed-off-by: Dev <dev@example.com>
---
 foo.c | 1 +
"""


def test_add_tags():
    text = backport.add_tags(SAMPLE, ["Git-commit: abc", "Patch-mainline: v7.3-rc1"], "Me <me@suse.de>")
    lines = text.splitlines()
    i = lines.index(" that wraps")
    assert lines[i + 1:i + 3] == ["Git-commit: abc", "Patch-mainline: v7.3-rc1"]
    assert "Signed-off-by: Dev <dev@example.com>\nAcked-by: Me <me@suse.de>\n---\n" in text
    with pytest.raises(ValueError):
        backport.add_tags("no headers", [])


def test_helpers():
    assert backport.mainline_from_describe("v7.3-rc1~12^2^2~6\n") == "v7.3-rc1"
    assert backport.mainline_from_describe("v7.2") == "v7.2"
    a = "diff --git a/x b/x\nindex 111..222 100644\n@@ -10,3 +10,4 @@ int f()\n+x\n"
    b = "diff --git a/x b/x\nindex 333..444 100644\n@@ -99,3 +99,4 @@ int f()\n+x\n"
    assert backport.strip_diff(a) == backport.strip_diff(b)
    assert backport.safe_name("fixes/linux-6.4-for-next") == "fixes_linux-6.4-for-next"


def test_mainline_tag_ignores_stable_tags(world):
    porter = backport.Backporter(world["cfg"], "SL-16.0", FakeUi([]), fetch=False)
    assert asyncio.run(porter.mainline_tag(world["a"])) == "v7.1-rc1"
    # Only in a stable tag: no mainline release yet.
    assert asyncio.run(porter.mainline_tag(world["stable"])) == ""

    plan = backport.plan_from_check("CVE-2026-1", (
        "Security fix for CVE-2026-1 bsc#42 with CVSS 5.3\n"
        "SL-16.0: MANUAL: backport 960c4a8069bfd352c48cc88592618f1ebe24c69e (Fixes: v6.12)\nACTION NEEDED!\n"))
    assert plan.refs == "CVE-2026-1 bsc#42"
    assert plan.commits == {"SL-16.0": "960c4a8069bfd352c48cc88592618f1ebe24c69e"}


# A small upstream repo, an "origin" kernel-source and its clone, with fake
# series_insert / sequence-patch / log scripts that really apply the series.

ENV = {"GIT_AUTHOR_NAME": "Dev", "GIT_AUTHOR_EMAIL": "dev@example.com", "GIT_COMMITTER_NAME": "Dev",
       "GIT_COMMITTER_EMAIL": "dev@example.com", "PATH": "/usr/bin:/bin"}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env={**ENV, "HOME": str(cwd)}, check=True,
                          capture_output=True, text=True).stdout.strip()


def commit_file(repo: Path, path: str, text: str, msg: str) -> str:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)
    git(repo, "add", path)
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


FOO = "".join(f"line {i}\n" for i in range(1, 21))
BAR = "".join(f"bar line number {i}\n" for i in range(1, 21))
OLD5 = "bar line five, the old way\n"  # how v6.12 (and so SUSE) has line 5

# Applies the series with patch(1). With --rapid it reports failures the way
# rapidquilt does ("Patch <name> FAILED" plus indented details).
SEQUENCE_PATCH = """#!/bin/sh
dir=; stop=; rapid=; fuzz=0
for a; do case "$a" in --fast) ;; --rapid) rapid=1 ;; --dir=*) dir="${a#--dir=}" ;; --fuzz=*) fuzz="${a#--fuzz=}" ;;
  *) stop="$a" ;; esac; done
here=$(pwd); tree="$dir/linux-6.12-test"; log="$dir/patch-6.12.log"
[ -n "$SLOW_SEQUENCE" ] && sleep 31.5  # for the abort test: a step that takes long
rm -rf "$tree"; mkdir -p "$tree"; cp -r vanilla/. "$tree/"; : > "$log"
for p in $(grep -E '^[[:space:]]+patches' series.conf | tr -d ' \\t'); do
  [ "$p" = "$stop" ] && break
  patch -d "$tree" -p1 -s --force -F"$fuzz" < "$here/$p" >> "$log" 2>&1 || {
    if [ -n "$rapid" ]; then
      echo "Patch $p FAILED"; echo "  File $(grep -m1 '^+++ b/' "$here/$p" | cut -c7-) FAILED"; echo "    Hunk #1: FAILED"
    else
      echo "All-in-one patch failed (not rolled back)."; echo "Logfile: $log"
    fi
    echo "[ Tree: $tree ]"; exit 1; }
done
echo "[ Tree: $tree ]"
"""
# Siblings come from .git/alt-siblings: "<sha> <sibling>" lines, like the real database.
ALT_LOOKUP = """#!/bin/sh
for a; do case "$a" in --no-scan) ;; *) sha="$a" ;; esac; done
[ -n "$LINUX_GIT" ] || exit 2
grep -h "^$sha" .git/alt-siblings 2>/dev/null | cut -d' ' -f2 | grep . || { echo "Error: not found" >&2; exit 1; }
"""
SERIES_INSERT = """#!/bin/sh
printf '\\t%s\\n' "$1" >> series.conf
"""
LOG = """#!/bin/sh
git add series.conf patches.suse
subject=$(git diff --cached --name-only -- patches.suse | head -1 | xargs grep -h '^Subject:' | sed 's/^Subject: //')
git commit -q -m "$subject (from scripts/log)."
"""


@pytest.fixture(params=["rapid", "fast"])
def world(tmp_path, request, monkeypatch):
    # Both apply-check paths; rapid only needs `rapidquilt` to be on PATH.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "rapidquilt").write_text("#!/bin/sh\n")
    (bin_dir / "rapidquilt").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    rapid = request.param == "rapid"
    linux = tmp_path / "linux"
    linux.mkdir()
    git(linux, "init", "-q", "-b", "master")
    commit_file(linux, "drivers/foo.c", FOO, "initial")
    commit_file(linux, "drivers/bar.c", BAR.replace("bar line number 5\n", OLD5), "add bar")
    git(linux, "tag", "v6.12")
    a = commit_file(linux, "drivers/foo.c", FOO.replace("line 10\n", "line 10 fixed\n"), "foo: fix line 10")
    # P rewrites line 5; the fix B builds on that, so B needs P first.
    p = commit_file(linux, "drivers/bar.c", BAR, "bar: modernize line 5")
    b = commit_file(linux, "drivers/bar.c", BAR.replace("bar line number 5\n", "bar line number 5 fixed\n"),
                    "bar: fix line 5")
    # The same change as A under another hash, merged through another tree.
    git(linux, "checkout", "-q", "-b", "side", "v6.12")
    commit_file(linux, "README", "side\n", "side: unrelated change")
    a2 = commit_file(linux, "drivers/foo.c", FOO.replace("line 10\n", "line 10 fixed\n"), "foo: fix line 10")
    git(linux, "checkout", "-q", "master")
    git(linux, "merge", "-q", "--no-ff", "-m", "Merge side", "side")
    git(linux, "tag", "v7.1-rc1")
    # Something only in a stable release.
    git(linux, "checkout", "-q", "-b", "stable", "v6.12")
    stable = commit_file(linux, "drivers/foo.c", FOO + "stable\n", "foo: stable-only change")
    git(linux, "tag", "v6.12.1")
    git(linux, "checkout", "-q", "master")

    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "SL-16.0")
    (origin / "vanilla" / "drivers").mkdir(parents=True)
    (origin / "vanilla" / "drivers" / "foo.c").write_text(FOO)
    # A stand-in for Kbuild: an object "fails to compile" when its source contains BROKEN.
    (origin / "vanilla" / "Makefile").write_text(
        "olddefconfig:\n\t@true\n"
        "%.o: %.c\n\t@if grep -q BROKEN $<; then echo \"$(CURDIR)/$<:3:5: error: broken code\"; exit 1; fi\n")
    # SUSE's bar.c is v6.12's, without P, so upstream B won't apply.
    (origin / "vanilla" / "drivers" / "bar.c").write_text(BAR.replace("bar line number 5\n", OLD5))
    (origin / "patches.suse").mkdir()
    (origin / "patches.suse" / ".keep").write_text("")
    (origin / "series.conf").write_text("# series\n")
    (origin / "blacklist.conf").write_text("# blacklist\n")
    (origin / "rpm").mkdir()
    (origin / "rpm" / "config.sh").write_text("SRCVERSION=6.12\n")
    for name, text in (("scripts/sequence-patch", SEQUENCE_PATCH), ("scripts/git_sort/series_insert", SERIES_INSERT),
                       ("scripts/log", LOG), ("scripts/alt-commits/alt-lookup", ALT_LOOKUP)):
        path = origin / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)
    git(origin, "add", ".")
    git(origin, "commit", "-q", "-m", "kernel-source")

    clone = tmp_path / "kernel-source"
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    git(clone, "config", "user.name", "Me")
    git(clone, "config", "user.email", "me@suse.de")
    cfg = KernelConfig(repo=str(clone), user="me", linux_git=str(linux), worktree_dir=str(tmp_path / "worktrees"),
                       scratch_dir=str(tmp_path / "scratch-{user}"), rapid=rapid)
    return {"cfg": cfg, "a": a, "b": b, "p": p, "a2": a2, "stable": stable, "origin": origin, "clone": clone}


class FakeUi:
    def __init__(self, answers):
        self.answers = list(answers)
        self.questions = []
        self.lines = []
        self.compared = []

    def log(self, text, style=""):
        self.lines.append(text)

    async def ask(self, question, choices, default):
        self.questions.append((question, [k for k, _ in choices]))
        return self.answers.pop(0)

    async def text(self, question):
        return self.answers.pop(0)

    async def view(self, title, text, **kwargs):
        self.lines.append(f"VIEW {title}")

    async def compare(self, title, left, right):
        self.compared.append((title, left.read_text(), right.read_text(), left.stat().st_mode & 0o777))


def run_backport(world, shas, answers, **kw):
    ui = FakeUi(answers)
    porter = backport.Backporter(world["cfg"], "SL-16.0", ui, refs="CVE-2026-1 bsc#42", fetch=False, **kw)
    outcomes = asyncio.run(porter.backport(shas))
    return porter, ui, outcomes


def test_backport_flow(world):
    origin_heads = git(world["origin"], "show-ref")

    # A applies (view it first, then backport); B doesn't (skip).
    porter, ui, outcomes = run_backport(world, [world["a"][:12], world["b"]], ["v", "y", "s"])
    assert [o.result for o in outcomes] == ["committed", "skipped"]
    assert ui.questions[0][1] == ["y", "v", "b", "s", "a"]
    # The failure offers the missing prerequisite P first, then keep.
    assert ui.questions[2][1][:3] == ["p", "e", "k"]
    assert any("prerequisite?" in line and world["p"][:12] in line and "[missing]" in line for line in ui.lines)
    assert any(line.startswith("VIEW") for line in ui.lines)
    assert any("FAILED" in line for line in ui.lines)  # the hunk report
    if world["cfg"].rapid:
        assert any(line.strip() == "Patch patches.suse/bar-fix-line-5.patch FAILED" for line in ui.lines)
        assert (porter.scratch / "rapidquilt.log").exists()
    assert porter.scratch.parent.name == "scratch-me"  # {user} filled in

    wt = porter.worktree
    assert wt.name == "SL-16.0-for-next" and git(wt, "status", "--porcelain") == ""
    assert git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "SL-16.0-for-next"
    assert git(wt, "log", "-1", "--format=%s") == "foo: fix line 10 (from scripts/log)."
    patch = (wt / "patches.suse" / "foo-fix-line-10.patch").read_text()
    assert f"Git-commit: {world['a']}\nPatch-mainline: v7.1-rc1\nReferences: CVE-2026-1 bsc#42\n" in patch
    assert "Acked-by: Me <me@suse.de>\n---\n" in patch
    # The user's checkout was not touched, and nothing went to origin.
    assert git(world["clone"], "rev-parse", "--abbrev-ref", "HEAD") == "SL-16.0"
    assert git(world["clone"], "status", "--porcelain") == ""
    assert git(world["origin"], "show-ref") == origin_heads
    summary = asyncio.run(porter.summary())
    assert summary[0] == "SL-16.0-for-next is 1 commits ahead of origin/SL-16.0. Nothing was pushed."
    assert "push origin SL-16.0-for-next:users/me/SL-16.0/for-next" in summary[-1]

    # Running again: A is already there; B gets blacklisted with a reason.
    _, _, outcomes = run_backport(world, [world["a"], world["b"]], ["b", "3"])
    assert [o.result for o in outcomes] == ["already", "blacklisted"]
    assert f"{world['b']} # CVE-2026-1 not applicable\n" in (wt / "blacklist.conf").read_text()
    assert git(wt, "log", "-1", "--format=%s") == "blacklist.conf: CVE-2026-1 bsc#42"
    _, _, outcomes = run_backport(world, [world["b"]], [])
    assert outcomes[0].result == "already" and "blacklisted" in outcomes[0].detail

    # The same change under another hash becomes an Alt-commit of A's patch.
    _, ui, outcomes = run_backport(world, [world["a2"]], ["u"])
    assert outcomes[0].result == "alt-commit"
    assert f"Git-commit: {world['a']}\nAlt-commit: {world['a2']}\n" in \
        (wt / "patches.suse" / "foo-fix-line-10.patch").read_text()
    assert git(wt, "status", "--porcelain") == ""
    assert git(world["origin"], "show-ref") == origin_heads


def test_keep_leaves_worktree_and_blocks_next_run(world):
    porter, _, outcomes = run_backport(world, [world["b"], world["a"]], ["k"])
    assert [o.result for o in outcomes] == ["kept"]  # stops after keeping
    wt = porter.worktree
    assert "series.conf" in git(wt, "status", "--porcelain")
    with pytest.raises(backport.BackportError, match="uncommitted changes"):
        run_backport(world, [world["a"]], ["q"])  # quit at the "worktree isn't clean" question
    with pytest.raises(backport.BackportError, match="uncommitted changes"):
        run_backport(world, [world["a"]], [], assume_yes=True)  # never resets on its own


def test_dirty_worktree_can_be_viewed_and_reset(world):
    porter, _, _ = run_backport(world, [world["b"]], ["k"])
    wt = porter.worktree
    # view, then reset but say no, then reset and confirm; then A is backported as usual
    porter, ui, outcomes = run_backport(world, [world["a"]], ["v", "r", "n", "r", "y", "y"])
    assert any(line == "VIEW uncommitted changes" for line in ui.lines)
    assert any("The worktree was reset." in line for line in ui.lines)
    assert [o.result for o in outcomes] == ["committed"]
    assert git(wt, "status", "--porcelain") == ""
    assert not (wt / "patches.suse" / "bar-fix-line-5.patch").exists()


def test_reset_is_never_offered_outside_the_dashboards_worktrees(world, tmp_path):
    # The branch is checked out in a checkout of the user's own (not under worktree_dir).
    clone = world["clone"]
    git(clone, "branch", "SL-16.0-for-next", "origin/SL-16.0")
    own = tmp_path / "my-checkout"
    git(clone, "worktree", "add", "-q", str(own), "SL-16.0-for-next")
    (own / "notes.txt").write_text("mine\n")
    ui = FakeUi(["r", "y"])
    porter = backport.Backporter(world["cfg"], "SL-16.0", ui, fetch=False)
    with pytest.raises(backport.BackportError, match="uncommitted changes"):
        asyncio.run(porter.backport([world["a"]]))
    assert ui.questions == [] and (own / "notes.txt").exists()


def test_old_transcripts_are_pruned(tmp_path, world):
    porter = backport.Backporter(world["cfg"], "SL-16.0", FakeUi([]), fetch=False)
    porter.transcript_dir = tmp_path / "t"
    porter.transcript_dir.mkdir()
    for i in range(60):
        (porter.transcript_dir / f"20260101-0000{i:02d}-x.json").write_text("[]")
    new = porter.new_transcript("abcdef1234567890")
    kept = sorted(porter.transcript_dir.glob("*.json"))
    assert len(kept) == backport.TRANSCRIPTS_KEPT - 1 and not new.exists()  # it's written by the session
    assert kept[0].name == "20260101-000011-x.json"  # the oldest went


def test_context_overflow_is_noticed():
    lines = []
    session = backport_ai.Session(OllamaConfig(model="m"), None, lambda text, style="": lines.append(text))
    session.num_ctx = 1000
    session.messages = [{"role": "user", "content": "x" * 30}]
    session.check_overflow(500)
    assert not session.overfull
    session.check_overflow(990)
    assert session.overfull and any("filled the context window" in line for line in lines)
    session.check_overflow(999)
    assert len(lines) == 1  # said once


def test_assume_yes_and_base_kernel(world):
    _, ui, outcomes = run_backport(world, ["v6.12", world["a"], world["b"], "nope"], [], assume_yes=True)
    assert [o.result for o in outcomes] == ["already", "committed", "skipped", "failed"]
    assert outcomes[0].detail == "part of v6.12"
    assert ui.questions == []


def test_rebases_a_branch_that_fell_behind(world):
    porter, _, _ = run_backport(world, [world["a"]], ["y"])
    origin = world["origin"]
    commit_file(origin, "README", "news\n", "upstream moved on")
    git(porter.cfg.path, "fetch", "-q", "origin")
    porter, ui, _ = run_backport(world, [world["a"]], [])
    assert any("1 commits behind" in line for line in ui.lines)
    wt = porter.worktree
    assert git(wt, "log", "-2", "--format=%s").splitlines() == [
        "foo: fix line 10 (from scripts/log).", "upstream moved on"]


def test_rapid_report_puts_our_patch_first_and_caps():
    out = "\n".join([
        "Applying 3 patches using 24 threads...",
        "File x is read-only; trying to patch anyway",
        "Patch patches.suse/other.patch FAILED",
        "  File a.c FAILED",
        "Patch patches.suse/ours.patch FAILED",
        "  File b.c FAILED",
        "    Hunk #1: FAILED \t@@ -1 +1 @@",
        "",
        "[ Tree: /x ]",
    ])
    assert backport.rapid_report(out, "patches.suse/ours.patch") == [
        "Patch patches.suse/ours.patch FAILED", "  File b.c FAILED", "    Hunk #1: FAILED \t@@ -1 +1 @@", "",
        "Patch patches.suse/other.patch FAILED", "  File a.c FAILED",
    ]
    long = "Patch p FAILED\n" + "\n".join(f"  line {i}" for i in range(300))
    report = backport.rapid_report(long, "p")
    assert len(report) == backport.REPORT_LINES + 1 and report[-1].startswith("… 181 more lines")


# Missing prerequisites and the model-assisted path

def test_prerequisites_first(world):
    porter, ui, outcomes = run_backport(world, [world["b"]], ["p", "y", "y"])
    assert [o.result for o in outcomes] == ["prerequisites", "committed", "committed"]
    assert [o.sha for o in outcomes] == [world["b"], world["p"], world["b"]]
    assert git(porter.worktree, "log", "-2", "--format=%s").splitlines() == [
        "bar: fix line 5 (from scripts/log).", "bar: modernize line 5 (from scripts/log)."]


class FakeOllama:
    """Scripted /api/chat replies; records what was sent."""

    def __init__(self, replies, capabilities=("completion", "tools", "thinking")):
        self.replies = list(replies)
        self.requests = []
        self.capabilities = list(capabilities)

    def __call__(self, request):
        body = json.loads(request.content)
        if request.url.path == "/api/show":
            return httpx.Response(200, json={"model_info": {"qwen35.context_length": 4096},
                                             "capabilities": self.capabilities})
        self.requests.append(body)
        return httpx.Response(200, json={"message": self.replies.pop(0)})

    @staticmethod
    def call(tool, **args):
        return {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": tool, "arguments": args}}]}


def ai_porter(world, replies, answers, **cfg):
    fake = FakeOllama(replies)
    ollama = OllamaConfig(model="test-model", compile_check=False, tool_budget=3, attempts=2, **cfg)
    ui = FakeUi(answers)
    porter = backport.Backporter(world["cfg"], "SL-16.0", ui, refs="CVE-2026-1 bsc#42", fetch=False,
                                 ollama=ollama, transport=httpx.MockTransport(fake))
    porter.transcript_dir = Path(world["cfg"].worktree_dir).parent / "transcripts"  # not the real one
    return porter, ui, fake


def test_ai_adapts_a_failing_patch(world):
    wrong = {"file": "drivers/bar.c", "old": "bar line number 5\n", "new": "x\n", "why": "guess"}
    right = {"file": "drivers/bar.c", "old": OLD5, "new": "bar line number 5 fixed\n",
             "why": "SUSE still has the old line 5"}
    replies = [
        FakeOllama.call("read_lines", tree="suse", file="drivers/bar.c", start=1, end=8),
        FakeOllama.call("propose_edits", edits=[wrong], note="first try"),
        FakeOllama.call("propose_edits", edits=[right], note="keep the old line 5 wording"),
    ]
    porter, ui, fake = ai_porter(world, replies, ["i", "", "v", "c"])
    outcomes = asyncio.run(porter.backport([world["b"]]))
    assert [o.result for o in outcomes] == ["adapted"]
    assert ui.questions[0][1][:2] == ["p", "i"]

    # What the model was told and given.
    first = fake.requests[0]
    assert first["model"] == "test-model" and first["options"]["num_ctx"] == 4096 and first["think"] == "low"
    assert {t["function"]["name"] for t in first["tools"]} >= {"get_function", "history", "propose_edits"}
    brief = first["messages"][1]["content"]
    assert "bar: fix line 5" in brief and "hunk #1" in brief and world["p"][:12] in brief
    lookup = fake.requests[1]["messages"][-1]
    assert lookup["role"] == "tool" and "bar line five, the old way" in lookup["content"]
    rejected = fake.requests[2]["messages"][-1]["content"]
    assert rejected.startswith("Rejected:") and "occurs 0 times" in rejected

    wt = porter.worktree
    patch = (wt / "patches.suse" / "bar-fix-line-5.patch").read_text()
    assert f"Git-commit: {world['b']}" in patch
    assert "[me: keep the old line 5 wording]\nAcked-by: Me <me@suse.de>\n---\n" in patch
    assert "-bar line five, the old way\n+bar line number 5 fixed\n" in patch
    assert git(wt, "status", "--porcelain") == "" and "bar: fix line 5" in git(wt, "log", "-1", "--format=%s")
    assert any(line.startswith("VIEW") for line in ui.lines)


def test_ai_gives_up_then_skip(world):
    porter, ui, _ = ai_porter(world, [FakeOllama.call("give_up", reason="needs the new locking first")], ["i", "", "s"])
    outcomes = asyncio.run(porter.backport([world["b"]]))
    assert [o.result for o in outcomes] == ["skipped"]
    assert any("gave up: needs the new locking first" in line for line in ui.lines)
    assert git(porter.worktree, "status", "--porcelain") == ""


def test_ai_budget_limits_the_tools(world):
    lookups = [FakeOllama.call("find_symbol", tree="suse", name=n) for n in ("bar", "foo", "line")]
    porter, ui, fake = ai_porter(world, [*lookups, FakeOllama.call("give_up", reason="enough")], ["i", "", "s"])
    asyncio.run(porter.backport([world["b"]]))
    assert len(fake.requests[2]["tools"]) == len(backport_ai.TOOLS)
    assert {t["function"]["name"] for t in fake.requests[3]["tools"]} == {"propose_edits", "give_up"}


def test_code_tools(world, tmp_path):
    linux = Path(world["cfg"].linux_git)
    base = tmp_path / "base"
    (base / "drivers").mkdir(parents=True)
    (base / "drivers" / "foo.c").write_text("int foo(void)\n{\n\treturn bar(1);\n}\n\nstatic int bar(int x)\n{\n"
                                            "\treturn x;\n}\n")
    (base / "drivers" / "bar.c").write_text("unused\n")
    work = tmp_path / "work"
    (work / "b" / "drivers").mkdir(parents=True)
    (work / "b" / "drivers" / "bar.c").write_text("overlay version\n")
    ws = backport_ai.Workspace(base, work, linux, world["b"], "6.12", Path(world["cfg"].repo),
                               [backport_ai.FilePatch("drivers/bar.c", "")], {})
    tools = backport_ai.CodeTools(ws, backported={world["p"]}, blacklisted=set())

    def call(tool, **args):
        return asyncio.run(tools.call(tool, args))

    fn = call("get_function", tree="suse", file="drivers/foo.c", name="bar")
    assert "static int bar(int x)" in fn and "return x;" in fn and "int foo" not in fn
    assert "overlay version" in call("read_lines", tree="suse", file="drivers/bar.c", start=1, end=5)
    hits = call("find_symbol", tree="suse", name="bar")
    assert "drivers/foo.c" in hits and "unused" not in hits
    assert "bar line number 5" in call("read_lines", tree="upstream_before", file="drivers/bar.c", start=5, end=5)
    history = call("history", file="drivers/bar.c")
    assert world["p"][:12] in history and "[backported]" in history
    assert "[NOT in the SUSE tree]" in call("show_commit", sha=world["a"][:12])
    assert call("read_lines", tree="suse", file="../etc/passwd", start=1, end=2).startswith("error: bad path")
    assert call("nonsense").startswith("error: no tool")


def test_patch_helpers():
    text = ("From x\nSubject: s\n\nbody\nAcked-by: Me <m>\n---\n f | 1 +\n\n"
            "diff --git a/f b/f\nindex 1..2 100644\n--- a/f\n+++ b/f\n@@ -1,2 +1,2 @@\n a\n-b\n+c\n"
            "@@ -9 +9 @@\n-y\n+z\n-- \n2.56.0\n")
    header, files = backport_ai.split_patch(text)
    assert header.startswith("From x") and files[0].path == "f" and len(files[0].hunks) == 2
    assert backport_ai.hunk_expected_lines(files[0].hunks[0]) == ["a", "b"]
    rapid = ["Patch p FAILED", "  File f FAILED", "    Hunk #1: OK with offset 2", "    Hunk #2: FAILED \t@@"]
    plain = ["checking file f", "Hunk #1 succeeded at 3.", "Hunk #2 FAILED at 9."]
    assert backport_ai.failed_hunks(rapid) == backport_ai.failed_hunks(plain) == {"f": {2}}


def test_ai_checks_model_capabilities(world):
    porter, ui, fake = ai_porter(world, [FakeOllama.call("give_up", reason="x")], ["i", "", "s"])
    fake.capabilities = ["completion", "tools"]  # e.g. qwen3-coder: no thinking
    asyncio.run(porter.backport([world["b"]]))
    assert fake.requests[0]["think"] is False
    assert any("no thinking" in line for line in ui.lines)

    porter, ui, fake = ai_porter(world, [], ["i", "s"])
    fake.capabilities = ["completion"]
    asyncio.run(porter.backport([world["b"]]))
    assert fake.requests == []
    assert any("doesn't support tool calls" in line for line in ui.lines)


def test_edits_sent_as_a_json_string(world):
    right = {"file": "drivers/bar.c", "old": OLD5, "new": "bar line number 5 fixed\n", "why": "w"}
    # The second one has raw tabs inside its strings, as qwen3-coder sends them.
    raw_tabs = json.dumps([right]).replace("\\t", "\t")
    replies = [FakeOllama.call("propose_edits", edits="not json", note="n"),
               FakeOllama.call("propose_edits", edits=raw_tabs, note="n")]
    porter, ui, fake = ai_porter(world, replies, ["i", "", "c"])
    outcomes = asyncio.run(porter.backport([world["b"]]))
    assert [o.result for o in outcomes] == ["adapted"]
    assert "isn't valid JSON" in fake.requests[1]["messages"][-1]["content"]
    transcript = json.loads(porter.last_transcript.read_text())
    assert transcript[0]["role"] == "system"
    assert transcript[-1]["role"] == "tool" and transcript[-1]["content"].startswith("Accepted")


def test_normalize_edits():
    raw = '[{"file": "f.c", "old": "\tint x;\\n", "new": "\tlong x;\\n", "why": "w"}]'  # a raw tab inside
    edits, problem = backport_ai.normalize_edits(raw)
    assert problem == "" and edits[0]["old"] == "\tint x;\n"
    assert backport_ai.normalize_edits({"file": "f.c"})[0] == [{"file": "f.c"}]
    assert "isn't valid JSON" in backport_ai.normalize_edits("[{oops")[1]
    assert backport_ai.normalize_edits([])[1] == "'edits' is empty"
    assert "array" in backport_ai.normalize_edits(["text"])[1]


def test_repeated_lookups_get_a_pointer(world):
    replies = [
        FakeOllama.call("read_lines", tree="suse", file="drivers/bar.c", start=1, end=10),
        FakeOllama.call("read_lines", tree="suse", file="drivers/bar.c", start=1, end=10),  # identical
        FakeOllama.call("read_lines", tree="suse", file="drivers/bar.c", start=3, end=6),  # inside #1
        FakeOllama.call("read_lines", tree="suse", file="drivers/bar.c", start=8, end=14),  # partly new
        FakeOllama.call("give_up", reason="done"),
    ]
    porter, ui, fake = ai_porter(world, replies, ["i", "", "s"])
    asyncio.run(porter.backport([world["b"]]))
    results = [m["content"] for m in fake.requests[-1]["messages"] if m["role"] == "tool"]
    assert results[0].startswith("[lookup #1]")
    assert results[1] == "Same as lookup #1 above; nothing has changed since."
    assert results[2] == "Lines 3-6 were already shown in lookup #1 (lines 1-10)."
    assert results[3].startswith("[lookup #2]")
    assert sum("repeat, pointed" in line for line in ui.lines) == 2


def test_ai_may_edit_other_files_and_create_new_ones(world):
    right = {"file": "drivers/bar.c", "old": OLD5, "new": "bar line number 5 fixed\n", "why": "w"}
    header = {"file": "drivers/foo.c", "old": "line 1\n", "new": "line 1 /* see bar.h */\n", "why": "w"}
    new_file = {"file": "drivers/bar.h", "old": "", "new": "#define BAR 5\n", "why": "w"}
    bad = {"file": "drivers/nope.c", "old": "x", "new": "y", "why": "w"}
    replies = [FakeOllama.call("propose_edits", edits=[right, bad], note="n"),
               FakeOllama.call("propose_edits", edits=[right, header, new_file], note="also a header")]
    porter, ui, fake = ai_porter(world, replies, ["i", "", "c"])
    outcomes = asyncio.run(porter.backport([world["b"]]))
    assert [o.result for o in outcomes] == ["adapted"]
    assert "drivers/nope.c doesn't exist; to create it, leave 'old' empty" in \
        fake.requests[1]["messages"][-1]["content"]
    patch = (porter.worktree / "patches.suse" / "bar-fix-line-5.patch").read_text()
    assert "diff --git a/drivers/bar.c b/drivers/bar.c" in patch
    assert "diff --git a/drivers/foo.c b/drivers/foo.c" in patch and "+line 1 /* see bar.h */" in patch
    assert "diff --git a/drivers/bar.h b/drivers/bar.h\nnew file mode 100644\n--- /dev/null\n" in patch


def test_cherry_pick_of_a_backported_commit(world):
    porter, _, _ = run_backport(world, [world["a"]], ["y"])
    linux = Path(world["cfg"].linux_git)
    # The same fix again on mainline, cherry-picked from A (as drm -next/-fixes do).
    git(linux, "checkout", "-q", "master")
    (linux / "drivers" / "other.c").write_text("x\n")
    git(linux, "add", ".")
    git(linux, "commit", "-q", "-m", f"foo: fix line 10 again\n\n(cherry picked from commit {world['a']})")
    git(linux, "tag", "v7.1-rc2")
    cp = git(linux, "rev-parse", "HEAD")
    porter, ui, outcomes = run_backport(world, [cp], ["u"])
    assert [o.result for o in outcomes] == ["alt-commit"]
    assert any("sibling (cherry-pick/duplicate) of" in line for line in ui.lines)
    assert f"Alt-commit: {cp}" in (porter.worktree / "patches.suse" / "foo-fix-line-10.patch").read_text()
    _, _, outcomes = run_backport(world, [cp], [])
    assert outcomes[0].result == "already"  # now found directly


def test_no_op_edits_are_rejected(world):
    same = {"file": "drivers/bar.c", "old": OLD5, "new": OLD5, "why": "already fixed"}
    replies = [FakeOllama.call("propose_edits", edits=[same], note="nothing"),
               FakeOllama.call("give_up", reason="the fix is already there")]
    porter, ui, fake = ai_porter(world, replies, ["i", "", "s"])
    outcomes = asyncio.run(porter.backport([world["b"]]))
    assert [o.result for o in outcomes] == ["skipped"]
    assert "edit 1 changes nothing" in fake.requests[1]["messages"][-1]["content"]



def sibling(world, sha, other):
    with open(world["clone"] / ".git" / "alt-siblings", "a") as f:
        f.write(f"{sha} {other}\n")


def test_alt_lookup_sibling_becomes_alt_commit(world):
    run_backport(world, [world["a"]], ["y"])
    # a2 carries A's change but no cherry-pick tag; only alt-lookup knows they belong together.
    sibling(world, world["a2"], world["a"])
    porter, ui, outcomes = run_backport(world, [world["a2"]], ["u"])
    assert [o.result for o in outcomes] == ["alt-commit"]
    assert any(f"sibling (cherry-pick/duplicate) of {world['a'][:12]}" in line for line in ui.lines)
    assert f"Alt-commit: {world['a2']}" in (porter.worktree / "patches.suse" / "foo-fix-line-10.patch").read_text()


def test_blacklisted_sibling(world):
    run_backport(world, [world["b"]], ["b", "3"])
    sibling(world, world["a"], world["b"])
    _, _, outcomes = run_backport(world, [world["a"]], [])
    assert outcomes[0].result == "already" and "is blacklisted" in outcomes[0].detail


def test_prerequisite_backported_under_a_sibling(world):
    # P is "missing", but SUSE has its sibling (A, for the sake of the test).
    run_backport(world, [world["a"]], ["y"])
    sibling(world, world["p"], world["a"])
    _, ui, _ = run_backport(world, [world["b"]], ["s"])
    assert any(world["p"][:12] in line and f"backported as {world['a'][:12]}" in line for line in ui.lines)
    assert ui.questions[0][1][0] != "p"  # nothing missing to offer


def test_missing_alt_database_is_mentioned_when_scans_are_off(world):
    world["cfg"].alt_scan = False
    _, ui, _ = run_backport(world, [world["a"]], ["y"])
    assert any("alt-lookup has no database yet" in line for line in ui.lines)


def test_viewer(tmp_path):
    out = tmp_path / "shown"
    argv = backport.viewer_command(f"tee {out}")
    assert argv[0] == "tee" and backport.run_viewer(argv, "diff --git a/x b/x\n")
    assert out.read_text() == "diff --git a/x b/x\n"
    assert backport.viewer_command("") is None
    assert backport.viewer_command("no-such-viewer-here") is None
    ui = backport.ConsoleUi(f"tee {out}")
    asyncio.run(ui.view("t", "second"))
    assert out.read_text() == "second"


def test_added_identifiers():
    patch = (
        "diff --git a/d/x.c b/d/x.c\n--- a/d/x.c\n+++ b/d/x.c\n@@ -1,3 +1,8 @@ int f(void)\n"
        " \tint ret = old_call(dev);\n"
        "+#define MY_LIMIT 4\n"
        "+static int local_helper(struct thing *t)\n"
        "+{\n"
        "+\tif (dev->new_field > MY_LIMIT)\n"
        "+\t\treturn -EINVAL;  // NEW_IN_COMMENT\n"
        "+\tpr_err(\"NOT_A_NAME %d\", new_api(t, NEW_FLAG));\n"
        "+\treturn local_helper(t) + sizeof(struct other_type);\n"
    )
    _, files = backport_ai.split_patch(patch)
    assert backport_ai.added_identifiers(files) == {"new_field", "new_api", "NEW_FLAG", "thing", "other_type"}


def test_applies_but_uses_what_suse_lacks(world):
    linux = Path(world["cfg"].linux_git)
    git(linux, "checkout", "-q", "master")
    # Q adds a helper; F, a fix that applies cleanly to SUSE's foo.c, calls it.
    commit_file(linux, "drivers/helper.c", "int new_helper(void)\n{\n\treturn 1;\n}\n", "helper: add new_helper")
    q = git(linux, "rev-parse", "HEAD")
    current = (linux / "drivers" / "foo.c").read_text()
    f = commit_file(linux, "drivers/foo.c", current.replace("line 15\n", "line 15\n\tnew_helper();\n"),
                    "foo: call new_helper after line 15")
    git(linux, "tag", "v7.1-rc3")
    _, ui, outcomes = run_backport(world, [f], ["s"])
    assert any("applies without changes" in line for line in ui.lines)
    assert any("uses what SUSE doesn't have: new_helper" in line for line in ui.lines)
    assert any(q[:12] in line and "[missing]" in line and "uses new_helper" in line for line in ui.lines)
    assert ui.questions[0][1][0] == "p"  # prerequisites first is offered, and the default



def test_compile_check_on_a_clean_apply(world):
    linux = Path(world["cfg"].linux_git)
    git(linux, "checkout", "-q", "master")
    current = (linux / "drivers" / "foo.c").read_text()
    f = commit_file(linux, "drivers/foo.c", current.replace("line 15\n", "line 15\nBROKEN\n"),
                    "foo: add something that doesn't build")
    git(linux, "tag", "v7.1-rc4")
    _, ui, outcomes = run_backport(world, [f], ["s"])
    assert any("applies without changes" in line for line in ui.lines)
    assert any("doesn't compile" in line for line in ui.lines)
    # Errors are shown relative to the tree.
    assert any(line.strip() == "drivers/foo.c:3:5: error: broken code" for line in ui.lines)
    assert ui.questions[0][1][:2] == ["e", "k"] and "y" in ui.questions[0][1]  # edit first; commit anyway still there
    assert outcomes[0].result == "skipped"

    # A patch that builds says so.
    _, ui, outcomes = run_backport(world, [world["a"]], ["y"])
    assert any(line.strip() == "It compiles." for line in ui.lines) and outcomes[0].result == "committed"


def test_compile_errors_go_to_the_assistant(world):
    linux = Path(world["cfg"].linux_git)
    git(linux, "checkout", "-q", "master")
    current = (linux / "drivers" / "foo.c").read_text()
    f = commit_file(linux, "drivers/foo.c", current.replace("line 15\n", "line 15\nBROKEN\n"),
                    "foo: add something that doesn't build")
    git(linux, "tag", "v7.1-rc5")
    porter, ui, fake = ai_porter(world, [FakeOllama.call("give_up", reason="needs a new API")], ["i", "", "s"])
    asyncio.run(porter.backport([f]))
    assert ui.questions[0][1][:3] == ["i", "e", "k"]
    brief = fake.requests[0]["messages"][1]["content"]
    assert "applies but doesn't compile" in brief and "error: broken code" in brief


def test_unbuildable_objects_are_skipped(world):
    porter, ui, _ = run_backport(world, [world["a"]], ["y"])
    asyncio.run(porter.sequence(rapid=world["cfg"].rapid))  # the run cleaned its trees up
    ok, errors = asyncio.run(porter.compile_files(["drivers/none.c", "drivers/foo.c"]))
    assert ok and errors == []



def test_questions_after_an_adapted_backport(world):
    right = {"file": "drivers/bar.c", "old": OLD5, "new": "bar line number 5 fixed\n", "why": "w"}
    replies = [
        FakeOllama.call("propose_edits", edits=[right], note="kept the old wording"),
        # Always asked first: what it did.
        {"role": "assistant", "content": "drivers/bar.c: edited the old line 5, SUSE lacks P."},
        # First question: it looks something up, then answers.
        FakeOllama.call("read_lines", tree="upstream_before", file="drivers/bar.c", start=4, end=6),
        {"role": "assistant", "content": "Upstream renamed line 5 in P; SUSE lacks P,\nso I edited the old line."},
        # Second question, asked later from the review menu.
        {"role": "assistant", "content": "No, nothing else is needed."},
    ]
    porter, ui, fake = ai_porter(world, replies, ["i", "Why did you change line 5?", "", "q",
                                                  "Anything else needed?", "", "c"])
    outcomes = asyncio.run(porter.backport([world["b"]]))
    assert [o.result for o in outcomes] == ["adapted"]
    assert "q" in ui.questions[-1][1]
    described = fake.requests[1]["messages"]
    assert described[-2]["role"] == "tool" and described[-2]["content"].startswith("Accepted")
    assert described[-1]["role"] == "user" and "Describe what you did" in described[-1]["content"]
    assert "  drivers/bar.c: edited the old line 5, SUSE lacks P." in ui.lines
    assert ui.lines.index("  What the assistant did:") < ui.lines.index("  you: Why did you change line 5?")
    asked = fake.requests[2]["messages"]
    assert asked[-1]["role"] == "user" and "Why did you change line 5?" in asked[-1]["content"]
    assert {t["function"]["name"] for t in fake.requests[1]["tools"]}.isdisjoint({"propose_edits", "give_up"})
    assert "  Upstream renamed line 5 in P; SUSE lacks P," in ui.lines and "  so I edited the old line." in ui.lines
    assert "  No, nothing else is needed." in ui.lines
    assert any("you: Anything else needed?" in line for line in ui.lines)


def test_questions_after_giving_up(world):
    replies = [FakeOllama.call("give_up", reason="needs P first"),
               {"role": "assistant", "content": "Tried line 5; it only exists after P."},
               {"role": "assistant", "content": "P renames line 5, which the fix builds on."}]
    porter, ui, fake = ai_porter(world, replies, ["i", "What does P change?", "", "s"])
    asyncio.run(porter.backport([world["b"]]))
    assert fake.requests[1]["messages"][-2] == {"role": "tool", "content": "Noted.", "tool_name": "give_up"}
    assert "why you gave up" in fake.requests[1]["messages"][-1]["content"]
    assert "  Tried line 5; it only exists after P." in ui.lines
    assert "  P renames line 5, which the fix builds on." in ui.lines



def test_dropped_hunks_need_a_reason_and_are_shown(world):
    linux = Path(world["cfg"].linux_git)
    git(linux, "checkout", "-q", "master")
    current = (linux / "drivers" / "bar.c").read_text()
    # Two hunks: line 5 fails on SUSE (it lacks P and B), line 18 applies.
    g = commit_file(linux, "drivers/bar.c",
                    current.replace("bar line number 5 fixed\n", "bar line number 5 changed\n")
                    .replace("bar line number 18\n", "bar line number 18 changed\n"), "bar: change lines 5 and 18")
    git(linux, "tag", "v7.1-rc6")
    replies = [
        # Leaves hunk 1 out without saying why: rejected.
        FakeOllama.call("propose_edits", edits=[], note="partial"),
        # Says why: accepted, the patch keeps only the hunk that applied.
        FakeOllama.call("propose_edits", edits=[], note="only line 18; line 5 is P's",
                        dropped=[{"file": "drivers/bar.c", "hunk": 1, "reason": "line 5 comes from P, not here"}]),
    ]
    porter, ui, fake = ai_porter(world, replies, ["i", "", "c"])
    outcomes = asyncio.run(porter.backport([g]))
    assert [o.result for o in outcomes] == ["adapted"]
    rejected = fake.requests[1]["messages"][-1]["content"]
    assert "These failed hunks aren't in your result: drivers/bar.c hunk #1" in rejected
    assert any("Dropped 1 of 1 failed hunk(s); this is a partial backport" in line for line in ui.lines)
    assert any("drivers/bar.c #1" in line and "line 5 comes from P, not here" in line for line in ui.lines)
    patch = (porter.worktree / "patches.suse" / "bar-change-lines-5-and-18.patch").read_text()
    assert "+bar line number 18 changed" in patch and "line number 5 changed" not in patch
    assert "[me: only line 18; line 5 is P's]" in patch


def test_dropped_hunks_detection():
    ws = backport_ai.Workspace(Path("/"), Path("/nonexistent"), Path("/"), "x", "6.12", Path("/"), [], {})
    assert backport_ai.dropped_hunks(ws) == []
    hunk = "@@ -1,3 +1,3 @@ static int f(void)\n ctx\n-old line here\n+new line here\n+}\n"
    assert backport_ai.hunk_header(hunk) == "static int f(void)"



def test_show_suse_patch(world, tmp_path):
    porter, _, _ = run_backport(world, [world["a"]], ["y"])
    ws = backport_ai.Workspace(tmp_path, tmp_path / "w", Path(world["cfg"].linux_git), world["b"], "6.12",
                               porter.worktree, [], {})
    tools = backport_ai.CodeTools(ws, set(), set())

    def call(**args):
        return asyncio.run(tools.call("show_suse_patch", args))

    full = call(name="foo-fix-line-10.patch")
    assert full.startswith("From ") and "+line 10 fixed" in full
    assert call(name="patches.suse/foo-fix-line-10.patch") == full
    part = call(name="foo-fix-line-10.patch", file="drivers/foo.c")
    assert "Subject: foo: fix line 10" in part and "diff --git a/drivers/foo.c" in part
    assert "doesn't touch drivers/bar.c" in call(name="foo-fix-line-10.patch", file="drivers/bar.c")
    assert call(name="nope.patch").startswith("error: no SUSE patch nope.patch")
    assert call(name="../../etc/passwd").startswith("error: bad path")
    assert "show_suse_patch" in {t["function"]["name"] for t in backport_ai.TOOLS}



def test_adapted_hunks_are_not_dropped(world):
    # The edit adapts hunk 1 differently from upstream ("…, but different"): adapted, not dropped.
    adapted = {"file": "drivers/bar.c", "old": OLD5, "new": "bar line number 5 fixed, but different\n", "why": "w"}
    porter, ui, fake = ai_porter(world, [FakeOllama.call("propose_edits", edits=[adapted], note="n")], ["i", "", "c"])
    outcomes = asyncio.run(porter.backport([world["b"]]))
    assert [o.result for o in outcomes] == ["adapted"]
    assert any("Adapted 1 of 1 failed hunk(s): drivers/bar.c #1" in line for line in ui.lines)
    assert not any("partial backport" in line for line in ui.lines)


def test_failed_hunks_come_from_patch_not_the_capped_report(world, tmp_path):
    base = tmp_path / "base"
    (base / "f").mkdir(parents=True)
    (base / "f" / "x.c").write_text("".join(f"line {i}\n" for i in range(1, 40)))
    upstream = "".join(f"line {i}\n" for i in range(1, 40))
    changed = upstream.replace("line 5\n", "line 5 x\n").replace("line 30\n", "line 30 x\n")
    (tmp_path / "u").mkdir()
    (tmp_path / "u" / "x.c").write_text(upstream.replace("line 30\n", "line thirty\n"))  # hunk 2 won't apply
    (tmp_path / "v").mkdir()
    (tmp_path / "v" / "x.c").write_text(changed.replace("line 30 x\n", "line thirty x\n"))
    diff = subprocess.run(["diff", "-u", "--label", "a/f/x.c", "--label", "b/f/x.c", "u/x.c", "v/x.c"],
                          cwd=tmp_path, capture_output=True, text=True).stdout
    text = "From x\nSubject: s\n\n---\ndiff --git a/f/x.c b/f/x.c\n" + diff
    ws = asyncio.run(backport_ai.prepare_workspace(base, tmp_path / "work", tmp_path, "x", "6.12", tmp_path,
                                                   text, report=["Patch p FAILED"]))  # a cut-off report
    assert ws.failed == {"f/x.c": {2}}



def test_hunk_in_a_missing_function_is_not_adapted(tmp_path):
    work = tmp_path / "work"
    (work / "b0" / "d").mkdir(parents=True)
    (work / "b0" / "d" / "x.c").write_text("int present(void)\n{\n\tint a;\n\tcommon();\n\treturn a;\n}\n")
    hunks = ["@@ -1,4 +1,4 @@ int present(void)\n \tint a;\n-\tcommon();\n+\tcommon2();\n",
             "@@ -9,4 +9,4 @@ int missing(void)\n \tint a;\n-\tcommon();\n+\tcommon3();\n"]
    ws = backport_ai.Workspace(tmp_path, work, tmp_path, "x", "6.12", tmp_path,
                               [backport_ai.FilePatch("d/x.c", "", hunks)], {"d/x.c": {1, 2}})
    edit = {"file": "d/x.c", "old": "\tcommon();\n", "new": "\tcommon2();\n"}
    assert backport_ai.adapted_hunks(ws, [edit]) == {("d/x.c", 1)}



def test_side_by_side_views(world):
    right = {"file": "drivers/bar.c", "old": OLD5, "new": "bar line number 5 fixed\n", "why": "w"}
    replies = [FakeOllama.call("propose_edits", edits=[right], note="n")]
    answers = ["i", "", "s", "1", "s", "2", "s", "3", "s", "b", "c"]
    porter, ui, _ = ai_porter(world, replies, answers)
    outcomes = asyncio.run(porter.backport([world["b"]]))
    assert [o.result for o in outcomes] == ["adapted"]
    view_menu = next(q for q in ui.questions if q[0] == "Compare side by side")
    assert view_menu[1] == ["1", "2", "3", "b"]  # in order; "fix in both kernels" first
    (t1, l1, r1, mode1), (t2, l2, r2, _), (t3, l3, r3, _) = ui.compared
    # 1: upstream with the fix | SUSE with the adapted patch
    assert t1 == "drivers/bar.c: upstream-fix | suse-adapted"
    assert "bar line number 5 fixed" in l1 and "bar line number 5 fixed" in r1 and mode1 == 0o444
    # 2: the two patches
    assert t2.endswith(".patch: upstream | adapted") and "-bar line number 5\n" in l2 and f"-{OLD5}" in r2
    # 3: SUSE before | after
    assert t3 == "drivers/bar.c: suse-before | suse-after" and OLD5 in l3 and OLD5 not in r3


def test_diff_command_and_builtin_side_by_side(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    assert backport.diff_command("nvim -R -O {left} {right}", a, b) == ["nvim", "-R", "-O", str(a), str(b)]
    assert backport.diff_command("diff -u", a, b) == ["diff", "-u", str(a), str(b)]
    assert backport.diff_command("no-such-tool {left}", a, b) is None
    assert backport.diff_command("", a, b) is None
    left = "".join(f"line {i}\n" for i in range(1, 30))
    right = left.replace("line 10\n", "line ten\n").replace("line 20\n", "")
    rows = backport.side_by_side_text(left, right, width=60).splitlines()
    assert len(rows) == 29  # the longer file; nothing inserted to line them up
    assert not any("---" in r for r in rows)
    assert rows[0].startswith("line 1 ") and rows[0].endswith("│ line 1")
    assert rows[9].endswith("│ line ten")
    assert rows[19].endswith("│ line 21")  # line 20 is gone on the right: the rest moves up
    assert rows[28].startswith("line 29 ") and rows[28].endswith("│")  # the right side has ended



def test_scratch_is_cleaned_after_a_run(world):
    porter, _, _ = run_backport(world, [world["b"]], ["s"])  # fails: builds the before-tree too
    left = sorted(p.name for p in porter.scratch.iterdir())
    assert not any(n.startswith("linux-") and not n.endswith(".orig") for n in left)
    assert "before" not in left and "assistant" not in left
    # everything, for `dashboard clean`; a branch being worked on is skipped
    lock = locks.try_lock(Path(world["cfg"].worktree_dir) / "SL-16.0-for-next.lock")
    removed, skipped = backport.clean_all_scratch(world["cfg"])
    assert (removed, skipped) == ([], ["SL-16.0-for-next"])
    locks.release(lock)
    removed, skipped = backport.clean_all_scratch(world["cfg"])
    assert removed == ["SL-16.0-for-next"] and not porter.scratch.exists()



def test_abort_at_a_question(world):
    # A is committed, then B fails: Esc, "yes, abort".
    porter, ui, outcomes = run_backport(world, [world["a"], world["b"]], ["y", backport.ABORT, "y"])
    assert [o.result for o in outcomes] == ["committed", "aborted"]
    assert ui.questions[-1][0].startswith("Abort the backport?") and ui.questions[-1][1] == ["n", "y"]
    wt = porter.worktree
    assert git(wt, "status", "--porcelain") == ""  # B's patch is gone again
    assert git(wt, "log", "-1", "--format=%s") == "foo: fix line 10 (from scripts/log)."  # A stays
    assert any("Aborted." in line for line in ui.lines)


def test_abort_then_go_back(world):
    _, ui, outcomes = run_backport(world, [world["b"]], [backport.ABORT, "n", "s"])
    assert [o.result for o in outcomes] == ["skipped"]
    assert ui.questions[0][0] == ui.questions[2][0]  # the same question again


def test_abort_while_a_step_runs(world, monkeypatch):
    import time

    monkeypatch.setenv("SLOW_SEQUENCE", "1")
    ui = FakeUi([])
    porter = backport.Backporter(world["cfg"], "SL-16.0", ui, fetch=False)

    async def run():
        task = asyncio.create_task(porter.backport([world["a"]]))
        for _ in range(500):
            if any("checking it applies" in line for line in ui.lines):
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.3)  # sequence-patch is sleeping now
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - started

    took = asyncio.run(run())
    assert took < 5  # not the 31.5 s of the step
    assert git(porter.worktree, "status", "--porcelain") == ""  # the inserted patch was undone
    left = subprocess.run(["pgrep", "-f", "^sleep 31[.]5$"], capture_output=True, text=True).stdout.split()
    assert left == []  # the whole process group was stopped


def test_dialogs_back_out():
    from textual.app import App

    from dashboard.screens import ChoiceScreen, TextScreen

    app = App()
    results = []

    async def run():
        async with app.run_test() as pilot:
            app.push_screen(ChoiceScreen("Q?", [("y", "yes"), ("n", "no")], "y"), results.append)
            await pilot.pause()
            await pilot.press("escape")
            app.push_screen(TextScreen("Reason:"), results.append)
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()

    asyncio.run(run())
    assert results == [backport.ABORT, ""]


def test_backport_screen_escape_aborts_a_running_step(monkeypatch, tmp_path):
    from dashboard import screens
    from dashboard.app import Dashboard
    from dashboard.config import load_config
    from dashboard.store import Store

    class SlowPorter:
        def __init__(self, cfg, branch, ui, *args, **kwargs):
            self.ui = ui

        async def backport(self, commits):
            self.ui.log("checking it applies…")
            await asyncio.sleep(60)

        async def summary(self):
            return []

        def close(self):
            pass

    monkeypatch.setattr(screens.backport, "Backporter", SlowPorter)
    app = Dashboard(load_config(tmp_path / "config.toml"), Store(":memory:"))

    async def run():
        async with app.run_test() as pilot:
            app.push_screen(screens.BackportScreen(app.config, {"branch": "SL-16.0", "commits": ["x"],
                                                                "refs": "", "mainline": ""}))
            await pilot.pause()
            screen = app.screen
            assert screen.running
            await pilot.press("escape")  # asks first
            await pilot.pause()
            assert isinstance(app.screen, screens.ConfirmScreen)
            await pilot.press("y")
            for _ in range(100):
                if not screen.running:
                    break
                await pilot.pause(0.02)
            assert not screen.running and app.screen is screen
            text = "\n".join(str(line.text) for line in screen.query_one(screens.RichLog).lines)
            assert "Aborted." in text
            await pilot.press("escape")  # now it closes
            await pilot.pause()
            assert app.screen is not screen

    asyncio.run(run())


class EditingUi(FakeUi):
    """FakeUi whose "editor" applies ``edits`` (functions on the patch text) one per call."""

    def __init__(self, answers, edits):
        super().__init__(answers)
        self.edits = list(edits)
        self.edited = []

    async def edit(self, path):
        if not self.edits:
            return False  # no editor
        text = path.read_text()
        self.edited.append(text)
        path.write_text(self.edits.pop(0)(text))
        return True


def test_edit_by_hand_then_commit(world):
    fix = lambda text: text.replace("-bar line number 5\n", f"-{OLD5}")  # noqa: E731
    ui = EditingUi(["e", "c"], [fix])
    porter = backport.Backporter(world["cfg"], "SL-16.0", ui, refs="CVE-2026-1 bsc#42", fetch=False)
    outcomes = asyncio.run(porter.backport([world["b"]]))
    assert [o.result for o in outcomes] == ["committed"] and "edited by hand" in outcomes[0].detail
    assert "e" in ui.questions[0][1] and ui.questions[1][1][0] == "c"  # applies now: commit offered first
    assert any("Your version applies." in line for line in ui.lines)
    wt = porter.worktree
    assert git(wt, "status", "--porcelain") == ""
    committed = git(wt, "show", "HEAD", "--", "patches.suse")
    assert f"+-{OLD5}" in committed


def test_edit_by_hand_discard_and_no_editor(world):
    broken = lambda text: text.replace("+bar line number 5 fixed", "+garbage")  # noqa: E731
    ui = EditingUi(["e", "d", "s"], [lambda text: "not a patch at all\n"])
    porter = backport.Backporter(world["cfg"], "SL-16.0", ui, refs="CVE-2026-1 bsc#42", fetch=False)
    outcomes = asyncio.run(porter.backport([world["b"]]))
    assert [o.result for o in outcomes] == ["skipped"]
    edited = ui.questions[1]
    assert edited[0].endswith("edited by hand") and "c" not in edited[1]  # doesn't apply: no commit
    assert any("Your edits were discarded." in line for line in ui.lines)
    assert ui.questions[2][0] == ui.questions[0][0]  # back to the first menu
    # No editor at all: the patch stays in the worktree, as "keep".
    ui = EditingUi(["e"], [])
    porter = backport.Backporter(world["cfg"], "SL-16.0", ui, refs="CVE-2026-1 bsc#42", fetch=False)
    outcomes = asyncio.run(porter.backport([world["b"]]))
    assert [o.result for o in outcomes] == ["kept"]
    assert any("No editor could be started" in line for line in ui.lines)


def test_editor_command(monkeypatch, tmp_path):
    monkeypatch.setenv("VISUAL", "")
    monkeypatch.setenv("EDITOR", "vi")
    f = tmp_path / "x.patch"
    assert backport.editor_command("", f)[-1] == str(f)
    assert backport.editor_command("sh -c 'true' {file}", f) == ["sh", "-c", "true", str(f)]
    assert backport.editor_command("no-such-editor", f) is None


def test_refresh_a_patch_that_applies_with_fuzz(world):
    linux = Path(world["cfg"].linux_git)
    # Upstream changed line 15 (SUSE didn't take that); the fix changes line 17, so line 15 is in its context.
    commit_file(linux, "drivers/foo.c", FOO.replace("line 10\n", "line 10 fixed\n").replace("line 15\n", "line 15 upstream\n"),
                "foo: reword line 15")
    fix = commit_file(linux, "drivers/foo.c", FOO.replace("line 10\n", "line 10 fixed\n")
                      .replace("line 15\n", "line 15 upstream\n").replace("line 17\n", "line 17 fixed\n"),
                      "foo: fix line 17")
    git(linux, "tag", "v7.2-rc1")
    porter, ui, outcomes = run_backport(world, [fix], ["f", "c"])
    assert ui.questions[0][1][0] == "f"  # offered first
    assert any("applies with fuzz" in line for line in ui.lines)
    assert ui.questions[1][0].endswith("context refreshed with fuzz") and ui.questions[1][1][0] == "c"
    assert [(o.result, o.detail) for o in outcomes] == [
        ("committed", "patches.suse/foo-fix-line-17.patch, context refreshed with fuzz")]
    patch = (porter.worktree / "patches.suse" / "foo-fix-line-17.patch").read_text()
    assert f"Git-commit: {fix}\nPatch-mainline: v7.2-rc1\nReferences: CVE-2026-1 bsc#42\n" in patch  # header kept
    assert "Subject: foo: fix line 17\n" in patch and "Acked-by: Me <me@suse.de>\n---\n" in patch
    assert " line 15\n" in patch and "line 15 upstream" not in patch  # SUSE's context now
    assert "-line 17\n+line 17 fixed\n" in patch
    assert "diff --git a/drivers/foo.c b/drivers/foo.c" in patch and "--- a/drivers/foo.c" in patch
    assert git(porter.worktree, "status", "--porcelain") == ""
    # It applies as it is now: the series' strict check passes.
    assert asyncio.run(porter.check_applies("foo-fix-line-17.patch")).applies


def test_refresh_is_not_offered_for_a_real_conflict(world):
    _, ui, outcomes = run_backport(world, [world["b"]], ["s"])
    assert "f" not in ui.questions[0][1] and outcomes[0].result == "skipped"


def test_rebase_drops_commits_already_upstream(world):
    porter, _, _ = run_backport(world, [world["a"]], ["y"])  # one local commit: foo's patch
    wt, origin = porter.worktree, world["origin"]
    # A local blacklist fix, like the one that was pushed and merged in another form.
    entries = "".join(f"{n:040x} # entry {n}\n" for n in range(1, 8))
    (origin / "blacklist.conf").write_text("# blacklist\n" + entries)
    git(origin, "commit", "-q", "-am", "blacklist entries")
    git(porter.cfg.path, "fetch", "-q", "origin")
    git(wt, "rebase", "-q", "origin/SL-16.0")
    (wt / "blacklist.conf").write_text("# blacklist\n" + entries.replace("# entry 4", "# entry 4, fixed"))
    git(wt, "commit", "-q", "-am", "blacklist.conf: fix entry 4")
    # Upstream: the same fix arrived, and more entries around it, so the context differs.
    (origin / "blacklist.conf").write_text(
        "# blacklist\n" + entries.replace("# entry 4", "# entry 4, fixed").replace("# entry 3\n", "# entry 3\n" + "e" * 40 + " # new\n"))
    git(origin, "commit", "-q", "-am", "merge: blacklist fix, and a new entry")
    commit_file(origin, "README", "news\n", "upstream moved on")
    git(porter.cfg.path, "fetch", "-q", "origin")

    porter, ui, _ = run_backport(world, [world["a"]], [])
    assert any("blacklist.conf: fix entry 4: already in origin/SL-16.0; dropped" in line for line in ui.lines)
    assert git(wt, "log", "--format=%s", "origin/SL-16.0..HEAD").splitlines() == ["foo: fix line 10 (from scripts/log)."]
    assert git(wt, "status", "--porcelain") == ""


def test_rebase_that_fails_leaves_the_branch_as_it_was(world):
    porter, _, _ = run_backport(world, [world["a"]], ["y"])
    wt, origin = porter.worktree, world["origin"]
    (wt / "blacklist.conf").write_text("# blacklist\n" + "a" * 40 + " # mine\n")
    git(wt, "commit", "-q", "-am", "blacklist.conf: mine")
    before = git(wt, "rev-parse", "HEAD")
    (origin / "blacklist.conf").write_text("# blacklist\n" + "b" * 40 + " # theirs\n")  # a real conflict
    git(origin, "commit", "-q", "-am", "theirs")
    git(porter.cfg.path, "fetch", "-q", "origin")
    with pytest.raises(backport.BackportError, match="failed at .* blacklist.conf: mine \\(left as it was\\)"):
        run_backport(world, [world["a"]], [])
    assert git(wt, "rev-parse", "HEAD") == before and git(wt, "status", "--porcelain") == ""


def test_a_broken_git_sort_cache_is_removed_and_the_script_run_again(tmp_path, monkeypatch):
    """An empty cache left by an interrupted rebuild makes every series_insert fail ("no such table: Dict")."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(backport, "GIT_SORT_LOCK", tmp_path / "git-sort.lock")
    cache = tmp_path / "git-sort"
    for path in (cache, tmp_path / "git-sort-shm", tmp_path / "git-sort-wal"):
        path.write_text("")
    calls = []

    async def series_insert():
        calls.append(cache.exists())
        if cache.exists():
            return 1, "Traceback …\ndbm.sqlite3.error: no such table: Dict\n"
        cache.write_text("rebuilt")
        return 0, ""

    assert asyncio.run(backport.git_sort_guarded(series_insert)) == (0, "")
    assert calls == [True, False] and cache.read_text() == "rebuilt"
    assert not (tmp_path / "git-sort-shm").exists()

    async def other_failure():  # anything else is just a failure: the cache stays
        return 1, "patches.suse/x.patch: no Git-commit tag"

    assert asyncio.run(backport.git_sort_guarded(other_failure))[0] == 1
    assert cache.read_text() == "rebuilt"

import asyncio
import subprocess
from pathlib import Path

import pytest

from dashboard.config import KernelConfig
from dashboard.sources import kernel
from dashboard.store import Store

PUSHED_OUTPUT = """\
Security fix for CVE-2026-74419 bsc#1278209 with CVSS 3.3
= 6e87001fe19f ("accel/amdxdna: Adjust size for copy_to_user()") merged v7.2-rc1~141^2~26^2~161
Link: https://git.kernel.org/linus/6e87001fe19f251e2ae14373bc76554358a13df2
SL-16.1: MANUAL: backport 6e87001fe19f251e2ae14373bc76554358a13df2 (Fixes: 850d71f6bf4c)
\tWW pending PR through origin/users/pjakobsson/SL-16.1/for-next No build status
SLE15-SP7: MANUAL: might need backport of 6e87001fe19f (Fixes: 850d71f6bf4c)
All eligible branches have warnings. If they are correct then there is NO ACTION NEEDED for 6e87001fe19f
ACTION NEEDED!

WW already backported in following branches
\torigin/fixes/linux-6.4 patches.suse/drm-amdkfd-Fix.patch patrik.jakobsson@suse.com (References: CVE-2026-74419 bsc#1278209)
\torigin/SUSE-2024 patches.suse/drm-amdkfd-Fix.patch patrik.jakobsson@suse.com (References: CVE-2026-74419 bsc#1278209)
"""


def test_parse_check():
    r = kernel.parse_check(PUSHED_OUTPUT)
    assert (r.bug, r.cvss, r.summary) == ("1278209", "3.3", "ACTION NEEDED!")
    assert r.needed == {"SL-16.1": "needed", "SLE15-SP7": "maybe"}
    assert r.commits == {"SL-16.1": "6e87001fe19f251e2ae14373bc76554358a13df2", "SLE15-SP7": "6e87001fe19f"}
    assert r.pending == {"SL-16.1"}
    assert r.backported == {"fixes/linux-6.4", "SUSE-2024"}

    done = kernel.parse_check("Security fix for CVE-1 bsc#2 with CVSS 5.3\nNO ACTION NEEDED: All relevant branches contain the fix!\n")
    assert done.summary.startswith("NO ACTION NEEDED") and not done.needed


def test_parse_grep_ignores_patch_bodies():
    out = (
        "origin/SL-16.0:patches.suse/a.patch:References: CVE-2026-1111 bsc#1\n"
        "origin/SL-16.0:patches.suse/b.patch:  this text mentions CVE-2026-2222\n"
        "origin/SL-16.1:blacklist.conf:abcdef1234 # CVE-2026-2222 bsc#2: not applicable\n"
        "origin/SL-16.1:patches.suse/c.patch:References: CVE-2026-9999\n"
    )
    assert kernel.parse_grep(out, {"CVE-2026-1111", "CVE-2026-2222"}) == {
        "origin/SL-16.0": {"CVE-2026-1111"},
        "origin/SL-16.1": {"CVE-2026-2222"},
    }


def test_overall_state():
    assert kernel.overall_state(["merged", "pushed"]) == "pushed"
    assert kernel.overall_state(["merged", "needed", "pushed"]) == "needed"
    assert kernel.overall_state(["merged"]) == "merged"
    assert kernel.overall_state([]) == "no branches"


# An end-to-end run against a throwaway "origin" and kernel-source clone.

def git(cwd: Path, *args: str, date: str = "2026-11-25T12:00:00+01:00") -> str:
    env = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date, "GIT_AUTHOR_NAME": "me",
           "GIT_AUTHOR_EMAIL": "me@suse.de", "GIT_COMMITTER_NAME": "me", "GIT_COMMITTER_EMAIL": "me@suse.de",
           "HOME": str(cwd), "PATH": "/usr/bin:/bin"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


def add_patch(repo: Path, name: str, cve: str, date: str) -> None:
    (repo / "patches.suse").mkdir(exist_ok=True)
    (repo / "patches.suse" / name).write_text(f"Subject: fix\nReferences: {cve} bsc#1\n\n---\n")
    git(repo, "add", ".", date=date)
    git(repo, "commit", "-q", "-m", f"fix ({cve} bsc#1).", date=date)


def make_repos(tmp_path: Path) -> Path:
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "SL-16.0")
    (origin / "series.conf").write_text("")
    git(origin, "add", ".")
    git(origin, "commit", "-q", "-m", "base", date="2026-11-01T12:00:00+00:00")
    git(origin, "branch", "SL-16.1")
    # CVE A: pushed to my SL-16.0 for-next and merged on 2026-11-27.
    git(origin, "checkout", "-q", "-b", "users/me/SL-16.0/for-next", "SL-16.0")
    add_patch(origin, "a.patch", "CVE-2026-1111", "2026-11-25T13:09:51+01:00")
    git(origin, "checkout", "-q", "SL-16.0")
    git(origin, "merge", "-q", "--no-ff", "-m", "Merge for-next", "users/me/SL-16.0/for-next",
        date="2026-11-27T10:37:06+01:00")
    # CVE B: pushed to my SL-16.1 for-next, not merged yet.
    git(origin, "checkout", "-q", "-b", "users/me/SL-16.1/for-next", "SL-16.1")
    add_patch(origin, "b.patch", "CVE-2026-2222", "2026-11-26T08:30:34+01:00")
    git(origin, "checkout", "-q", "SL-16.0")

    clone = tmp_path / "kernel-source"
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    # The fake check script: CVE B still needs SL-16.1 (pending), C needs SLE15-SP7.
    script = clone / "scripts" / "check-kernel-fix"
    script.parent.mkdir()
    script.write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "CVE-2026-2222) printf 'Security fix for CVE-2026-2222 bsc#2 with CVSS 3.3\\n"
        "SL-16.1: MANUAL: backport abc (Fixes: v6.12)\\n"
        "\\tWW pending PR through origin/users/me/SL-16.1/for-next\\nACTION NEEDED!\\n' ;;\n"
        "CVE-2026-3333) printf 'Security fix for CVE-2026-3333 bsc#3 with CVSS 7.0\\n"
        "SLE15-SP7: MANUAL: backport 960c4a8069bfd352c48cc88592618f1ebe24c69e (Fixes: v6.4)\\nACTION NEEDED!\\n' ;;\n"
        "*) echo 'NO ACTION NEEDED: All relevant branches contain the fix!' ;;\n"
        "esac\n"
    )
    script.chmod(0o755)
    return clone


def test_update_end_to_end(tmp_path):
    clone = make_repos(tmp_path)
    cfg = KernelConfig(repo=str(clone), user="me")
    store = Store(":memory:")
    cves = {
        "CVE-2026-1111": {"bug": "1", "title": "VUL-0: CVE-2026-1111: kernel: a"},
        "CVE-2026-2222": {"bug": "2", "title": "VUL-0: CVE-2026-2222: kernel: b"},
        "CVE-2026-3333": {"bug": "3", "title": "VUL-0: CVE-2026-3333: kernel: c"},
    }
    steps, seen = [], []

    def changed(busy):  # what's being worked on, and the CVEs with rows stored by then
        seen.append((busy, {r["cve"] for r in store.cve_branches()}))

    errors = asyncio.run(kernel.update(cfg, store, cves, progress=lambda *step: steps.append(step), changed=changed))
    assert errors == []
    # Each CVE's rows are stored as soon as its check-kernel-fix has run, not all at the end.
    assert [b for b, _ in seen if b] == [{"CVE-2026-1111"}, {"CVE-2026-2222"}, {"CVE-2026-3333"}]
    checking_c = next(i for i, (busy, _) in enumerate(seen) if busy == {"CVE-2026-3333"})
    assert "CVE-2026-3333" not in seen[checking_c][1]  # no rows before its check…
    assert "CVE-2026-3333" in seen[checking_c + 1][1]  # …stored right after it
    # fetch, the branches, three check-kernel-fix runs, then the apply test (not run here): six steps
    assert [s[1:] for s in steps] == [(0, 6), (1, 6), (2, 6), (3, 6), (4, 6)]
    assert steps[0][0] == "git fetch origin…" and steps[1][0] == "checking branches…"
    assert steps[2][0] == "check-kernel-fix CVE-2026-1111 (1 of 3)…"

    rows = {(r["cve"], r["branch"]): r for r in store.cve_branches()}
    assert {k: r["state"] for k, r in rows.items()} == {
        ("CVE-2026-1111", "SL-16.0"): "merged",
        ("CVE-2026-2222", "SL-16.1"): "pushed",
        ("CVE-2026-3333", "SLE15-SP7"): "needed",
    }
    # Dates come from git and are stored in UTC.
    a = rows[("CVE-2026-1111", "SL-16.0")]
    assert (a["pushed_at"], a["merged_at"]) == ("2026-11-25T12:09:51+00:00", "2026-11-27T09:37:06+00:00")
    assert rows[("CVE-2026-2222", "SL-16.1")]["pushed_at"] == "2026-11-26T07:30:34+00:00"
    assert store.cve("CVE-2026-3333")["cvss"] == "7.0"

    # The weekly report gets the pushes and merges, filed under the bug.
    acts = {(a.key, a.text) for a in store.cve_activities("2026-11-23", "2026-11-30")}
    assert acts == {
        ("bugzilla:1", "Pushed to for-next: SL-16.0"),
        ("bugzilla:1", "Merged into: SL-16.0"),
        ("bugzilla:2", "Pushed to for-next: SL-16.1"),
    }

    items = {i.id: i for i in kernel.cve_items(store, "https://bz")}
    assert items["CVE-2026-3333"].attention and items["CVE-2026-3333"].status == "needed"
    assert items["CVE-2026-2222"].status == "pushed" and not items["CVE-2026-2222"].attention
    assert items["CVE-2026-1111"].url == "https://bz/show_bug.cgi?id=1"
    assert all(not i.extra["owner"] for i in items.values())  # all mine

    # Merge B upstream; the next run (script results cached) notices without re-running it.
    origin = tmp_path / "origin"
    git(origin, "checkout", "-q", "SL-16.1")
    git(origin, "merge", "-q", "--no-ff", "-m", "Merge for-next", "users/me/SL-16.1/for-next",
        date="2026-11-28T09:00:00+00:00")
    (clone / "scripts" / "check-kernel-fix").write_text("#!/bin/sh\nexit 1\n")  # must not be called
    asyncio.run(kernel.update(cfg, store, cves))
    b = {r["branch"]: r for r in store.cve_branches("CVE-2026-2222")}["SL-16.1"]
    assert (b["state"], b["merged_at"]) == ("merged", "2026-11-28T09:00:00+00:00")
    assert store.cve("CVE-2026-2222")["summary"] == "ACTION NEEDED!"  # cached, not re-run


def test_fetch_problem_explains_the_cause():
    dns = "ssh: Could not resolve hostname kerncvs.suse.de: Name or service not known\nfatal: Could not read from remote repository.\n\nPlease make sure you have the correct access rights\nand the repository exists.\n"
    assert kernel.fetch_problem(dns, 128).startswith("can't resolve the git server's name: is the VPN up?")
    assert "Name or service not known" in kernel.fetch_problem(dns, 128)  # the tool's own words follow
    assert "ssh-agent" in kernel.fetch_problem("git@host: Permission denied (publickey).", 128)
    assert "VPN" in kernel.fetch_problem("ssh: connect to host x port 22: Connection timed out", 255)
    assert kernel.fetch_problem("", 124) == "git fetch origin timed out"
    assert kernel.fetch_problem("something else", 1) == "git fetch origin failed (something else)"


def test_failing_fetch_and_script_are_reported_and_keep_old_results(tmp_path):
    clone = make_repos(tmp_path)
    cfg = KernelConfig(repo=str(clone), user="me")
    store = Store(":memory:")
    cves = {"CVE-2026-2222": {"bug": "2", "title": "t"}}
    assert asyncio.run(kernel.update(cfg, store, cves)) == []
    good = store.cve("CVE-2026-2222")["output"]

    # The server is gone and the script breaks.
    git(clone, "remote", "set-url", "origin", str(tmp_path / "gone"))
    (clone / "scripts" / "check-kernel-fix").write_text("#!/bin/sh\necho 'LINUX_GIT is not set' >&2\nexit 1\n")
    errors = asyncio.run(kernel.update(cfg, store, cves, force=True))
    assert len(errors) == 2
    assert errors[0].startswith("git fetch origin failed (") and "Using the refs from the last" in errors[0]
    assert errors[1] == ("check-kernel-fix CVE-2026-2222 failed (keeping the previous result): "
                         "LINUX_GIT is not set")
    assert store.cve("CVE-2026-2222")["output"] == good
    # Branch states still come from the refs we have.
    assert {r["branch"]: r["state"] for r in store.cve_branches("CVE-2026-2222")} == {"SL-16.1": "pushed"}


def test_unreadable_check_output_is_flagged():
    assert kernel.unreadable_check("CVE-1", kernel.parse_check("Security fix for CVE-1 bsc#2\nACTION NEEDED!\n")) \
        .startswith("check-kernel-fix CVE-1 says ACTION NEEDED, but no branch could be read")
    assert "no verdict line" in kernel.unreadable_check("CVE-1", kernel.parse_check("Security fix for CVE-1\n"))
    assert kernel.unreadable_check("CVE-1", kernel.parse_check(PUSHED_OUTPUT)) == ""
    assert kernel.unreadable_check("CVE-1", kernel.parse_check("NO ACTION NEEDED: all good\n")) == ""



def test_cves_once_mine_stay_watched(tmp_path):
    from dashboard.store import Store

    store = Store(tmp_path / "db")
    store.set_cve_assignment({"CVE-2026-1": {"bug": "1", "title": "one"}, "CVE-2026-2": {"bug": "2", "title": "two"},
                              "CVE-2026-3": {"bug": "3", "title": "three"}})
    for cve, state in (("CVE-2026-1", "merged"), ("CVE-2026-2", "needed"), ("CVE-2026-3", "pushed")):
        store.set_cve_branches(cve, [{"branch": "SL-16.0", "state": state}])
    # Bug 3 handed back by me, bug 2 taken by someone else: only 1 is mine now.
    store.save_cve("CVE-2026-3", handled_at="2026-11-30T10:00:00+00:00")
    store.set_cve_assignment({"CVE-2026-1": {"bug": "1", "title": "one"}})
    items = {i.id: i for i in kernel.cve_items(store, "https://bz")}
    assert list(items) [0] == "CVE-2026-1" and set(items) == {"CVE-2026-1", "CVE-2026-2", "CVE-2026-3"}
    assert items["CVE-2026-1"].extra["owner"] == ""
    assert items["CVE-2026-2"].extra["owner"] == "reassigned" and not items["CVE-2026-2"].attention
    assert items["CVE-2026-3"].extra["owner"] == "handed back" and not items["CVE-2026-3"].attention
    assert "Handed back to the security team 2026-11-30" in items["CVE-2026-3"].detail
    # A new branch needs the fix of the CVE I handed back: it wants me again.
    store.set_cve_branches("CVE-2026-3", [{"branch": "SL-16.0", "state": "pushed"},
                                          {"branch": "SL-16.1", "state": "needed"}])
    assert next(i for i in kernel.cve_items(store, "https://bz") if i.id == "CVE-2026-3").attention
    # Reassigned to me again: mine, and no longer "handed back".
    store.set_cve_assignment({"CVE-2026-3": {"bug": "3", "title": "three"}})
    assert next(i for i in kernel.cve_items(store, "https://bz") if i.id == "CVE-2026-3").extra["owner"] == ""


def test_not_handled():
    assert kernel.not_handled([]) and "no branches" in kernel.not_handled([])[0]
    assert kernel.not_handled([{"branch": "A", "state": "merged"}, {"branch": "B", "state": "pushed"}]) == []
    assert kernel.not_handled([{"branch": "A", "state": "merged"}, {"branch": "B", "state": "maybe"},
                               {"branch": "C", "state": "needed"}]) == ["B maybe", "C needed"]


def test_hand_back_runs_modify_bugs(tmp_path):
    from dashboard.config import KernelConfig

    repo = tmp_path / "ks"
    (repo / "scripts/python").mkdir(parents=True)
    script = repo / "scripts/python/modify-bugs"
    script.write_text(f"#!/bin/sh\necho \"$@\" > {tmp_path}/args\n")
    script.chmod(0o755)
    cfg = KernelConfig(repo=str(repo))
    asyncio.run(kernel.hand_back(cfg, "1281143"))
    assert (tmp_path / "args").read_text().split() == ["-B", "1281143", "--resolved-cve"]
    script.write_text("#!/bin/sh\necho 'Failed to update bugs... {1}: denied' >&2\nexit 1\n")
    with pytest.raises(kernel.SourceError, match="Failed to update bugs"):
        asyncio.run(kernel.hand_back(cfg, "1"))


def test_history_of_my_commits(tmp_path):
    from datetime import datetime, timezone

    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "SL-16.1")
    git(origin, "commit", "-q", "--allow-empty", "-m", "base", date="2026-11-01T10:00:00+00:00")
    # Merged into SL-16.1 during the week: a CVE fix and a Jira feature backport.
    git(origin, "commit", "-q", "--allow-empty", "-m", "drm/x: Fix y (CVE-2026-1111 bsc#11).",
        date="2026-11-24T10:00:00+00:00")
    git(origin, "checkout", "-q", "-b", "users/me/SL-16.1/for-next")
    git(origin, "commit", "-q", "--allow-empty", "-m", "i2c: Use polling (jsc#PED-7).",
        date="2026-11-25T10:00:00+00:00")
    git(origin, "commit", "-q", "--allow-empty", "-m", "blacklist.conf: not applicable",
        date="2026-11-26T10:00:00+00:00")
    git(origin, "commit", "-q", "--allow-empty", "-m", "too late (git-fixes).", date="2026-12-01T10:00:00+00:00")
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "someone else's"], cwd=origin, check=True,
                   env={"GIT_AUTHOR_NAME": "o", "GIT_AUTHOR_EMAIL": "o@suse.de", "GIT_COMMITTER_NAME": "o",
                        "GIT_COMMITTER_EMAIL": "o@suse.de", "GIT_AUTHOR_DATE": "2026-11-25T10:00:00+00:00",
                        "GIT_COMMITTER_DATE": "2026-11-25T10:00:00+00:00", "HOME": str(origin),
                        "PATH": "/usr/bin:/bin"})
    clone = tmp_path / "ks"
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    git(clone, "config", "user.email", "me@suse.de")
    cfg = KernelConfig(repo=str(clone), user="me")
    start, end = datetime(2026, 11, 23, tzinfo=timezone.utc), datetime(2026, 11, 30, tzinfo=timezone.utc)
    found = asyncio.run(kernel.history(cfg, start, end))
    got = {c.subject: (c.tags, c.branches) for c in found}
    assert got == {
        "drm/x: Fix y (CVE-2026-1111 bsc#11).": (["CVE-2026-1111", "bsc#11"], {"SL-16.1": "merged"}),
        "i2c: Use polling (jsc#PED-7).": (["jsc#PED-7"], {"SL-16.1": "for-next"}),
        "blacklist.conf: not applicable": ([], {"SL-16.1": "for-next"}),
    }


def test_cve_deadlines(tmp_path):
    from datetime import date

    today = date(2026, 12, 1)
    assert kernel.deadline_info("", False, today)["state"] == "none"
    assert kernel.deadline_info("2026-12-01", False, today) == {"text": "2026-12-01 today", "state": "soon", "days": 0}
    assert kernel.deadline_info("2026-12-20", False, today)["text"] == "2026-12-20 in 19d"
    assert kernel.deadline_info("2026-12-20", False, today)["state"] == "ok"
    assert kernel.deadline_info("2026-11-28", False, today) == {"text": "2026-11-28 3d late", "state": "late",
                                                                "days": -3}
    assert kernel.deadline_info("2026-11-28", True, today)["state"] == "done"  # met: no alarm

    store = Store(tmp_path / "db")
    store.set_cve_assignment({"CVE-2026-1001": {"bug": "1", "title": "a", "deadline": "2027-01-01"},
                              "CVE-2026-1002": {"bug": "2", "title": "b", "deadline": "2026-11-28"},
                              "CVE-2026-1003": {"bug": "3", "title": "c", "deadline": ""}})
    store.set_cve_branches("CVE-2026-1001", [{"branch": "SL-16.0", "state": "needed"}])
    store.set_cve_branches("CVE-2026-1002", [{"branch": "SL-16.0", "state": "pushed"}])
    items = kernel.cve_items(store, "https://bz", today)
    assert [i.id for i in items] == ["CVE-2026-1002", "CVE-2026-1001", "CVE-2026-1003"]  # soonest first
    late = items[0]
    assert late.extra["deadline"]["state"] == "done" and "Deadline: 2026-11-28 (every branch" in late.detail
    assert items[1].extra["deadline"]["state"] == "ok" and items[1].attention
    store.set_cve_branches("CVE-2026-1002", [{"branch": "SL-16.0", "state": "needed"}])
    assert kernel.cve_items(store, "https://bz", today)[0].extra["deadline"]["state"] == "late"


def test_a_backport_in_my_local_work_branch_shows_as_local(tmp_path):
    """Backported into <branch>-for-next but not pushed: "local", read right away without a fetch or the script."""
    clone = make_repos(tmp_path)
    cfg = KernelConfig(repo=str(clone), user="me")
    store = Store(":memory:")
    cves = {"CVE-2026-3333": {"bug": "3", "title": "t"}, "CVE-2026-2222": {"bug": "2", "title": "t"}}
    assert asyncio.run(kernel.update(cfg, store, cves)) == []
    assert {r["branch"]: r["state"] for r in store.cve_branches("CVE-2026-3333")} == {"SLE15-SP7": "needed"}

    git(clone, "checkout", "-q", "-b", "SLE15-SP7-for-next")
    add_patch(clone, "c.patch", "CVE-2026-3333", "2026-12-07T22:38:13+01:00")
    git(clone, "checkout", "-q", "SL-16.0")
    assert not (clone / "scripts").exists()  # committed into the work branch: the script can't run now
    git(clone, "remote", "set-url", "origin", str(tmp_path / "gone"))  # nor can a fetch
    assert asyncio.run(kernel.update(cfg, store, cves, force=True, branches_only=True)) == []
    assert {r["branch"]: r["state"] for r in store.cve_branches("CVE-2026-3333")} == {"SLE15-SP7": "local"}
    assert {r["branch"]: r["state"] for r in store.cve_branches("CVE-2026-2222")} == {"SL-16.1": "pushed"}
    item = {i.id: i for i in kernel.cve_items(store, "https://bz")}["CVE-2026-3333"]
    assert item.status == "local" and not item.attention
    assert item.extra["not_handled"] == ["SLE15-SP7 local"]  # not pushed: can't be marked as handled yet

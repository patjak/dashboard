import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from dashboard.config import KernelConfig, load_config
from dashboard.models import Item
from dashboard.sources import SourceError, gitfixes, kernel
from dashboard.store import Store

ME = "me@suse.de"

def spinning(label) -> bool:
    """A spinner frame in a tab label, e.g. "CVEs (3, ⠹)"."""
    from dashboard.widgets import SPINNER

    return any(frame in str(label) for frame in SPINNER)



def git(cwd, *args):
    env = {"GIT_AUTHOR_NAME": "me", "GIT_AUTHOR_EMAIL": ME, "GIT_COMMITTER_NAME": "me", "GIT_COMMITTER_EMAIL": ME,
           "HOME": str(cwd), "PATH": os.environ["PATH"]}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def commit_patch(repo, name, sha):
    (repo / "patches.suse").mkdir(exist_ok=True)
    (repo / "patches.suse" / name).write_text(f"Subject: x\nGit-commit: {sha}\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", name)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """An upstream clone with three fixes, a kernel-source clone, and fake git-suse/git-fixes."""
    up = tmp_path / "up"
    up.mkdir()
    git(up, "init", "-q", "-b", "master")
    git(up, "commit", "-q", "--allow-empty", "-m", "base")
    git(up, "tag", "v6.12")
    shas = []
    for message in ("drm/a: Fix one; really\n\nCc: <stable@vger.kernel.org> # v6.12", "drm/b: Fix two", "net: theirs"):
        git(up, "commit", "-q", "--allow-empty", "-m", message)
        shas.append(git(up, "rev-parse", "HEAD"))
    linux = tmp_path / "linux"
    git(tmp_path, "clone", "-q", str(up), str(linux))

    origin = tmp_path / "origin"
    (origin / "rpm").mkdir(parents=True)
    git(origin, "init", "-q", "-b", "SL-16.1")
    (origin / "rpm/config.sh").write_text("SRCVERSION=6.12\n")
    (origin / "blacklist.conf").write_text("")
    (origin / "series.conf").write_text("\tpatches.suse/old.patch\n\tpatches.suse/last.patch\n")
    (origin / "scripts/git_sort").mkdir(parents=True)
    (origin / "scripts/sequence-patch").write_text(
        "#!/bin/sh\nd=${2#--dir=}; mkdir -p $d/linux-6.12 $d/linux-6.12.orig\n"
        "printf '\\npatches.suse/old.patch\\npatches.suse/last.patch\\n' > $d/linux-6.12/series\n"
        "echo \"[ Tree: $d/linux-6.12 ]\"\n")
    (origin / "scripts/git_sort/series_insert").write_text(  # between the two
        "#!/bin/sh\nfor p; do sed -i \"/last.patch/i\\\\\t$p\" series.conf; done\n")
    for script in ("sequence-patch", "git_sort/series_insert"):
        (origin / "scripts" / script).chmod(0o755)
    commit_patch(origin, "old.patch", "0" * 40)
    ks = tmp_path / "ks"
    git(tmp_path, "clone", "-q", str(origin), str(ks))
    git(ks, "config", "user.email", ME)

    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "git-suse").write_text("#!/bin/sh\nexit 0\n")
    (tools / "git-fixes").write_text(
        "#!/bin/sh\ncat <<END\n"
        f"{ME};{shas[0]};patches.suse/old.patch;drm/a: Fix one; really\n"
        f"{ME};{shas[1]};patches.suse/old.patch;drm/b: Fix two\n"
        f"other@suse.de;{shas[2]};patches.suse/x.patch;net: theirs\nEND\n")
    (tools / "suse-get-maintainers").write_text(
        f"#!/bin/sh\necho '{shas[0]},\"COMPUTE ACCELERATION\",a@suse.com,b@suse.com'\n")
    (tools / "rapidquilt").write_text(  # "Fix two" conflicts (with fuzz too, unless fuzzy-ok exists)
        "#!/bin/sh\nz=0\nwhile [ $# -gt 0 ]; do case $1 in --directory) d=$2;; --patch-directory) p=$2;; "
        "--fuzz) z=$2;; esac; shift; done\n"
        # strict runs go to series.log, runs with fuzz to fuzz.log
        f"if [ $z = 0 ]; then paste -sd' ' $d/series >> {tmp_path}/series.log; "
        f"else paste -sd' ' $d/series >> {tmp_path}/fuzz.log; fi\nf=$(grep git-fix $d/series)\n"
        f"[ $z != 0 ] && [ -e {tmp_path}/fuzzy-ok ] && exit 0\n"
        "grep -q 'Fix two' $p/$f && { echo \"Patch $f FAILED\"; exit 1; }\nexit 0\n")
    for tool in tools.iterdir():
        tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    cfg = KernelConfig(repo=str(ks), user="me", linux_git=str(linux), gitfix_branches=["SL-16.1", "SL-16.0"],
                       scratch_dir=str(tmp_path / "scratch"))
    return {"log": tmp_path / "series.log", "cfg": cfg, "shas": shas, "origin": origin, "ks": ks, "tools": tools, "store": Store(":memory:")}


def test_check_and_states(world):
    cfg, store, shas, ks = world["cfg"], world["store"], world["shas"], world["ks"]

    def listed():
        states = asyncio.run(gitfixes.branch_states(cfg, store))
        return {i.extra["sha"]: i.extra["branches"] for i in gitfixes.combine(cfg, store, states)}

    assert gitfixes.due(cfg, store)
    errors = asyncio.run(gitfixes.check(cfg, store))
    assert errors == ["SL-16.0: there is no origin/SL-16.0"]  # the other branch is still listed
    assert listed() == {shas[0]: {"SL-16.1": "needed"}, shas[1]: {"SL-16.1": "needed"}}  # not theirs
    one = next(i for i in gitfixes.combine(cfg, store, {}) if i.extra["sha"] == shas[0])
    assert one.title == "drm/a: Fix one; really" and one.extra["stable"]
    assert "fixes patches.suse/old.patch" in one.detail
    assert one.extra["category"] == "COMPUTE ACCELERATION" and "Category: COMPUTE ACCELERATION" in one.detail
    assert gitfixes.matches(one, "compute") and not gitfixes.matches(one, "graphics")

    # Backported in the work branch, then pushed, then merged: local, pushed, gone.
    git(ks, "checkout", "-q", "-b", "SL-16.1-for-next")
    commit_patch(ks, "one.patch", shas[0])
    assert listed()[shas[0]] == {"SL-16.1": "local"}
    git(ks, "push", "-q", "origin", "HEAD:users/me/SL-16.1/for-next")
    assert listed()[shas[0]] == {"SL-16.1": "pushed"}
    git(world["origin"], "merge", "-q", "users/me/SL-16.1/for-next")
    git(ks, "fetch", "-q")
    assert shas[0] not in listed()
    # A blacklist entry counts too.
    (ks / "blacklist.conf").write_text(f"{shas[1]} # not needed\n")
    git(ks, "commit", "-q", "-am", "blacklist")
    assert listed() == {shas[1]: {"SL-16.1": "local"}}


def test_a_failing_run_keeps_the_old_list(world):
    cfg, store = world["cfg"], world["store"]
    cfg.gitfix_branches = ["SL-16.1"]
    assert asyncio.run(gitfixes.check(cfg, store)) == []
    assert not gitfixes.due(cfg, store)
    old = store.load_cache("gitfixes:SL-16.1")[1]
    del old[0].extra["category"]  # from before categories: checked again right away
    store.save_cache("gitfixes:SL-16.1", old)
    assert gitfixes.due(cfg, store)
    (world["tools"] / "git-fixes").write_text("#!/bin/sh\necho broken >&2\nexit 3\n")
    assert asyncio.run(gitfixes.check(cfg, store)) == ["SL-16.1: git-fixes: broken"]
    assert len(gitfixes.combine(cfg, store, {})) == 2


def fix(n, title, stable=False):
    sha = str(n) * 40
    return Item("gitfixes", sha[:12], title, kind="gitfix", updated=f"2026-11-0{n}T00:00:00+00:00",
                extra={"sha": sha, "base": "b", "stable": stable, "patches": ["patches.suse/p.patch"]})


def test_the_tab(monkeypatch, tmp_path):
    from textual.widgets import TabbedContent

    from dashboard.app import Dashboard
    from dashboard.screens import BackportDialog

    store = Store(":memory:")
    store.save_cache("gitfixes:SL-16.1", [fix(1, "drm/amdgpu: [one]", True), fix(2, "drm/i915: two"), fix(3, "drm/xe: three")])
    store.save_cache("gitfixes:SL-16.0", [fix(1, "drm/amdgpu: [one]", True)])
    cfg = load_config(tmp_path / "config.toml")
    (tmp_path / "ks/.git").mkdir(parents=True)
    cfg.kernel.repo, cfg.kernel.user = str(tmp_path / "ks"), "me"
    monkeypatch.setattr(gitfixes, "unavailable", lambda cfg: "")

    async def branch_states(cfg, store):
        return {"SL-16.1": {"3" * 40: "pushed"}}

    monkeypatch.setattr(gitfixes, "branch_states", branch_states)
    app = Dashboard(cfg, store)
    monkeypatch.setattr(app, "action_refresh", lambda: None)

    def ids():
        table = app.table("gitfixes")
        return [str(table.get_row_at(i)[1])[0] for i in range(table.row_count)]

    async def run():
        async with app.run_test(size=(180, 45)) as pilot:
            await app.workers.wait_for_complete()
            overview = app.table("overview")
            assert str(overview.get_row_at(0)[3]) == "2 needed" and "SL-16.1: 2, SL-16.0: 1" in str(overview.get_row_at(0)[5])
            await pilot.press("8")
            await pilot.pause()
            assert app.query_one(TabbedContent).active == "gitfixes" and ids() == ["2", "1", "3"]  # needed first
            # Filter: typing doesn't trigger the app's keys.
            await pilot.press("slash", *"amdgpu", "enter")
            await pilot.pause()
            assert ids() == ["1"] and app.focused is app.table("gitfixes")
            app.query_one("#gitfix-filter").value = ":stable"
            await pilot.pause()
            assert ids() == ["1"]
            app.query_one("#gitfix-filter").value = ""
            await pilot.pause()
            # Select two and backport: oldest first, per branch.
            app.table("gitfixes").move_cursor(row=0)
            await pilot.press("space", "space", "b")
            await pilot.pause()
            assert isinstance(app.screen, BackportDialog)
            assert app.screen.query_one("#commits").value == f"{'1' * 40} {'2' * 40}"
            assert app.screen.query_one("#refs").value == "git-fixes"
            app.screen.query_one("#branch").value = "SL-16.0"
            await pilot.pause()
            assert app.screen.query_one("#commits").value == "1" * 40
            await pilot.press("escape")
            await pilot.pause()
            # A tracked CVE's fix gets the CVE's references, and isn't mixed with git-fixes.
            store.save_cve("CVE-2026-1001", bug="7", output=f"Security fix for CVE-2026-1001 bsc#7 with CVSS 5\n"
                           f"SL-16.1: MANUAL: backport {'2' * 40} (Fixes: 1)\nACTION NEEDED!\n")
            app.populate_all()
            await pilot.press("b")
            await pilot.pause()
            assert app.screen.query_one("#commits").value == "1" * 40
            await pilot.press("escape")
            app.gitfix_selected = {f"gitfixes:{'2' * 12}"}
            await pilot.press("b")
            await pilot.pause()
            assert app.screen.query_one("#refs").value == "CVE-2026-1001 bsc#7"
            assert app.screen.query_one("#commits").value == "2" * 40
            await pilot.press("escape")
            app.gitfix_selected = {f"gitfixes:{n * 12}" for n in "12"}
            await pilot.pause()
            # Hide both, find them again with :hidden, unhide one.
            await pilot.press("h")
            await pilot.pause()
            assert ids() == ["3"]
            app.query_one("#gitfix-filter").value = ":hidden"
            await pilot.pause()
            assert ids() == ["2", "1"]
            app.table("gitfixes").move_cursor(row=0)
            await pilot.press("h")
            app.query_one("#gitfix-filter").value = ""
            await pilot.pause()
            assert ids() == ["2", "3"]

    asyncio.run(run())


def test_a_running_check_shows_on_the_tab(monkeypatch, tmp_path):
    from textual.widgets import TabbedContent

    from dashboard.app import Dashboard

    monkeypatch.setattr(gitfixes, "unavailable", lambda cfg: "")
    app = Dashboard(load_config(tmp_path / "config.toml"), Store(":memory:"))
    monkeypatch.setattr(app, "action_refresh", lambda: None)

    async def run():
        go = asyncio.Event()

        async def check(cfg, store, progress, changed=None):
            progress("SL-16.1 (1 of 2)…", 1, 3)
            await go.wait()
            return []

        monkeypatch.setattr(gitfixes, "check", check)
        async with app.run_test(size=(180, 45)) as pilot:
            status = app.query_one("#gitfix-status")
            tab = app.query_one(TabbedContent).get_tab("gitfixes")
            await pilot.press("8")
            await pilot.pause()
            assert not status.display
            await pilot.press("c")
            await pilot.pause()
            assert status.display and status.region.height == 1 and "SL-16.1 (1 of 2)" in str(status.render())
            assert spinning(tab.label)
            go.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not status.display and not spinning(tab.label)

    asyncio.run(run())


def test_each_fix_shows_while_its_tried_and_when_done(monkeypatch, tmp_path):
    """A running check: the fix being tried has a spinner; a branch's list shows before the end of the check."""
    from dashboard.app import Dashboard
    from dashboard.widgets import SPINNER

    monkeypatch.setattr(gitfixes, "unavailable", lambda cfg: "")
    cfg = load_config(tmp_path / "config.toml")
    cfg.kernel.gitfix_branches = ["SL-16.1"]
    store = Store(":memory:")
    app = Dashboard(cfg, store)
    monkeypatch.setattr(app, "action_refresh", lambda: None)
    monkeypatch.setattr(app, "update_gitfix_states", lambda: None)
    gates = [asyncio.Event(), asyncio.Event()]

    async def check(cfg, store, progress, changed=None):
        one, two = fix(1, "drm/one"), fix(2, "drm/two")
        store.save_cache(gitfixes.cache_name("SL-16.1"), [one, two])
        changed({one.extra["sha"]})
        await gates[0].wait()
        one.extra["applies"] = "clean"
        store.save_cache(gitfixes.cache_name("SL-16.1"), [one, two])
        changed({two.extra["sha"]})
        await gates[1].wait()
        return []

    monkeypatch.setattr(gitfixes, "check", check)

    async def run():
        async with app.run_test(size=(180, 45)) as pilot:
            table = app.table("gitfixes")

            def rows():
                return {str(table.get_row_at(i)[1]): (str(table.get_row_at(i)[0])[0] in SPINNER,
                                                      str(table.get_row_at(i)[4]))
                        for i in range(table.row_count)}

            await pilot.press("8", "c")
            await pilot.pause(0.05)
            assert rows() == {"111111111111": (True, "?"), "222222222222": (False, "?")}
            gates[0].set()
            await pilot.pause(0.05)
            assert rows() == {"111111111111": (False, "clean"), "222222222222": (True, "?")}
            gates[1].set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not any(busy for busy, _ in rows().values())

    asyncio.run(run())


def test_one_category_at_a_time(monkeypatch, tmp_path):
    from dashboard.app import Dashboard

    store = Store(":memory:")
    fixes = [fix(1, "drm/one"), fix(2, "drm/two"), fix(3, "accel/three"), fix(4, "odd")]
    for item, category in zip(fixes, ["GRAPHICS", "GRAPHICS", "COMPUTE ACCELERATION", ""]):
        item.extra["category"] = category
    store.save_cache("gitfixes:SL-16.1", fixes)
    app = Dashboard(load_config(tmp_path / "config.toml"), store)
    monkeypatch.setattr(gitfixes, "unavailable", lambda cfg: "off")
    monkeypatch.setattr(app, "action_refresh", lambda: None)

    def state():
        table = app.table("gitfixes")
        return app.gitfix_category, "".join(str(table.get_row_at(i)[1])[0] for i in range(table.row_count))

    async def run():
        async with app.run_test(size=(180, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("8")
            await pilot.pause()
            line = app.query_one("#gitfix-categories")
            assert str(line.render()).split() == "All 4 GRAPHICS 2 COMPUTE ACCELERATION 1 Other 1".split()
            assert state() == ("", "4321")
            seen = []
            for key in ("g", "g", "g", "g", "G"):
                await pilot.press(key)
                await pilot.pause()
                seen.append(state())
            assert seen == [("GRAPHICS", "21"), ("COMPUTE ACCELERATION", "3"), ("Other", "4"), ("", "4321"), ("Other", "4")]
            await pilot.click("#gitfix-categories", offset=(13, 0))  # on GRAPHICS
            await pilot.pause()
            assert state() == ("GRAPHICS", "21")
            app.query_one("#gitfix-filter").value = "two"  # the filter works within the category
            await pilot.pause()
            assert state() == ("GRAPHICS", "2") and "COMPUTE ACCELERATION 0" in str(line.render())

    asyncio.run(run())


def test_does_it_apply(world):
    cfg, store, shas, ks, log = (world[k] for k in ("cfg", "store", "shas", "ks", "log"))
    cfg.gitfix_branches = ["SL-16.1"]

    def results():
        assert asyncio.run(gitfixes.check(cfg, store)) == []
        return {i.extra["sha"]: i.extra["apply"]["SL-16.1"] for i in gitfixes.combine(cfg, store, {})}

    (ks / "blacklist.conf").write_text("# being edited\n")  # not clean: not tried, the list is still made
    assert results() == {shas[0]: "", shas[1]: ""} and not log.exists()
    git(ks, "checkout", "-q", "blacklist.conf")
    (ks / "notes.txt").write_text("untracked files don't matter")
    assert results() == {shas[0]: "clean", shas[1]: "conflicts"}
    tried = log.read_text().splitlines()  # each alone, at its place in the series
    assert tried == [f"patches.suse/old.patch patches.suse/git-fix-{sha}.patch patches.suse/last.patch" for sha in shas[:2]]
    assert results() == {shas[0]: "clean", shas[1]: "conflicts"} and len(log.read_text().splitlines()) == 2  # kept
    items = gitfixes.combine(cfg, store, {})
    assert [i.extra["sha"] for i in items if gitfixes.matches(i, ":clean")] == [shas[0]]
    # Nothing left behind, and the checkout is as it was.
    assert not (Path(cfg.scratch_dir) / "gitfixes").exists()
    assert len(git(ks, "worktree", "list").splitlines()) == 1 and git(ks, "status", "--porcelain") == "?? notes.txt"
    # The branch moved: tried again.
    commit_patch(world["origin"], "new.patch", "9" * 40)
    results()
    assert len(log.read_text().splitlines()) == 4


def test_show(world):
    cfg, sha = world["cfg"], world["shas"][0]
    text = asyncio.run(gitfixes.show(cfg, sha))
    assert text.startswith(f"commit {sha}") and "drm/a: Fix one" in text
    with pytest.raises(SourceError, match="git show 999999999999"):
        asyncio.run(gitfixes.show(cfg, "9" * 40))


def test_enter_and_double_click_view_the_commit(monkeypatch, tmp_path):
    from dashboard.app import Dashboard

    store = Store(":memory:")
    store.save_cache("gitfixes:SL-16.1", [fix(1, "drm: one"), fix(2, "drm: two")])
    cfg = load_config(tmp_path / "config.toml")
    cfg.kernel.gitfix_branches = ["SL-16.1"]
    monkeypatch.setattr(gitfixes, "unavailable", lambda cfg: "")
    viewed = []

    async def branch_states(cfg, store):
        return {}

    async def show(cfg, sha):
        return f"commit {sha}"

    from dashboard import app as app_module
    from dashboard.viewer import ViewerScreen

    class Recorder(ViewerScreen):
        def __init__(self, title, subject, *args, **kwargs):
            super().__init__(title, subject, *args, **kwargs)
            viewed.append(subject.text[7])
            subjects.append(subject)

    subjects = []
    monkeypatch.setattr(app_module, "ViewerScreen", Recorder)
    monkeypatch.setattr(gitfixes, "branch_states", branch_states)
    monkeypatch.setattr(kernel, "show", show)
    app = Dashboard(cfg, store)
    monkeypatch.setattr(app, "action_refresh", lambda: None)

    async def run():
        async with app.run_test(size=(180, 45)) as pilot:
            await pilot.press("8")
            await pilot.pause()
            table = app.table("gitfixes")
            first, second = (str(table.get_row_at(i)[1])[0] for i in range(2))

            async def settle():
                await pilot.pause()
                await app.workers.wait_for_complete()
                await pilot.pause()
                if len(app.screen_stack) > 1:
                    assert isinstance(app.screen, ViewerScreen)
                    await pilot.press("q")
                    await pilot.pause()

            await pilot.press("enter")
            await settle()
            assert viewed == [first]
            await pilot.click(table, offset=(6, 2))  # row 2; one click only moves there
            await settle()
            assert viewed == [first] and table.cursor_row == 1
            await pilot.double_click(table, offset=(6, 2))
            await settle()
            assert viewed == [first, second]
            await pilot.double_click(table, offset=(6, 0))  # the header
            await settle()
            assert viewed == [first, second]

    asyncio.run(run())


def test_cve_commits_are_tried_too(world):
    from dashboard.sources import kernel

    cfg, store, shas, ks, log = (world[k] for k in ("cfg", "store", "shas", "ks", "log"))
    script = ks / "scripts/check-kernel-fix"  # untracked: the checkout still counts as clean
    script.write_text(
        "#!/bin/sh\ncase $1 in\n"
        f"CVE-2026-1) echo 'SL-16.1: MANUAL: backport {shas[0][:12]} (Fixes: v6.12)';;\n"
        f"CVE-2026-2) echo 'SL-16.1: MANUAL: might need backport of {shas[1]} (Fixes: v6.12)';;\n"
        "CVE-2026-3) echo 'SL-16.1: MANUAL: backport 0123456789ab (Fixes: v6.12)';;\n"
        "esac\necho 'ACTION NEEDED!'\n")
    script.chmod(0o755)
    cves = {f"CVE-2026-{n}": {"bug": str(n), "title": f"CVE-2026-{n}: kernel: {n}"} for n in (1, 2, 3)}

    def applies():
        return {r["cve"]: r["applies"] for r in store.cve_branches()}

    assert asyncio.run(kernel.update(cfg, store, cves)) == []
    assert applies() == {"CVE-2026-1": "clean", "CVE-2026-2": "conflicts", "CVE-2026-3": ""}  # 3: not upstream
    assert len(log.read_text().splitlines()) == 2
    items = {i.id: i for i in kernel.cve_items(store, "https://bz")}
    assert items["CVE-2026-1"].extra["applies"] == {"SL-16.1": "clean"}
    assert f"SL-16.1: needed, {shas[0][:12]} applies cleanly" in items["CVE-2026-1"].detail
    assert not (Path(cfg.scratch_dir) / "cves").exists() and len(git(ks, "worktree", "list").splitlines()) == 1

    # Kept: the next check doesn't try them again, even after the branch moved, for a while.
    commit_patch(world["origin"], "new.patch", "9" * 40)
    assert asyncio.run(kernel.update(cfg, store, cves, force=True)) == []
    assert applies()["CVE-2026-1"] == "clean" and len(log.read_text().splitlines()) == 2
    store.db.execute("UPDATE cve_branches SET applies_at = '2026-01-01T00:00:00+00:00'")
    asyncio.run(kernel.update(cfg, store, cves))
    assert len(log.read_text().splitlines()) == 4
    # Not with uncommitted changes in kernel-source: nothing is tried, the old results stay.
    store.db.execute("UPDATE cve_branches SET applies_at = '2026-01-01T00:00:00+00:00', applies_base = ''")
    (ks / "blacklist.conf").write_text("# being edited\n")
    asyncio.run(kernel.update(cfg, store, cves))
    assert len(log.read_text().splitlines()) == 4 and applies()["CVE-2026-2"] == "conflicts"


def test_the_commits_of_a_cve():
    result = kernel.parse_check(
        "Security fix for CVE-2026-1 bsc#1 with CVSS 5\n= 3c44cbcec5eb (\"drm: x\") merged v7.3\n"
        "Link: https://git.kernel.org/linus/3c44cbcec5eb370713bbd2c315ed7c34d8ccec2b\n"
        "SL-16.1: MANUAL: backport 3c44cbcec5eb370713bbd2c315ed7c34d8ccec2b (Fixes: 31f7efcdca4d)\n"
        "SLE15-SP7: MANUAL: backport 0123456789ab (Fixes: 31f7efcdca4d)\nACTION NEEDED!\n")
    assert result.upstream() == ["3c44cbcec5eb370713bbd2c315ed7c34d8ccec2b", "0123456789ab"]


def test_enter_on_a_cve_views_its_commit(monkeypatch, tmp_path):
    from dashboard.app import Dashboard

    store = Store(":memory:")
    store.save_cve("CVE-2026-1", bug="1", title="CVE-2026-1: kernel: one", summary="NO ACTION NEEDED",
                   output="Link: https://git.kernel.org/linus/" + "a" * 40 + "\nNO ACTION NEEDED: all there\n")
    store.save_cve("CVE-2026-2", bug="2", title="CVE-2026-2: kernel: two", output="")
    shown, viewed = [], []

    async def show(cfg, *shas):
        shown.append(shas)
        return "commit"

    from dashboard import app as app_module
    from dashboard.viewer import ViewerScreen

    class Recorder(ViewerScreen):
        def __init__(self, title, subject, *args, **kwargs):
            super().__init__(title, subject, *args, **kwargs)
            viewed.append(title)
            subjects.append(subject)

    subjects = []
    monkeypatch.setattr(app_module, "ViewerScreen", Recorder)
    monkeypatch.setattr(kernel, "show", show)
    app = Dashboard(load_config(tmp_path / "config.toml"), store)
    monkeypatch.setattr(app, "action_refresh", lambda: None)

    async def run():
        async with app.run_test(size=(180, 45)) as pilot:
            await pilot.press("5")
            await pilot.pause()
            assert app.query_one("TabbedContent").active == "cves"
            table = app.table("cves")
            rows = [str(table.get_row_at(i)[1]) for i in range(table.row_count)]
            table.move_cursor(row=rows.index("CVE-2026-1"))
            await pilot.press("enter")
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert shown == [("a" * 40,)] and viewed == ["CVE-2026-1: kernel: one"]
            assert subjects[0].kind == "kernel" and subjects[0].sha == "a" * 40
            await pilot.press("q")
            await pilot.pause()
            table.move_cursor(row=rows.index("CVE-2026-2"))
            await pilot.press("enter")
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert len(shown) == 1  # nothing known: a warning instead

    asyncio.run(run())


def test_a_fix_that_applies_with_fuzz(world, tmp_path):
    cfg, store, shas = world["cfg"], world["store"], world["shas"]
    cfg.gitfix_branches = ["SL-16.1"]
    (tmp_path / "fuzzy-ok").touch()  # "Fix two" fails as it is, but applies with fuzz
    assert asyncio.run(gitfixes.check(cfg, store)) == []
    found = {i.extra["sha"]: i.extra["apply"]["SL-16.1"] for i in gitfixes.combine(cfg, store, {})}
    assert found == {shas[0]: "clean", shas[1]: "fuzz"}
    assert (tmp_path / "fuzz.log").read_text().count("\n") == 1  # only the one that failed was tried again
    item = next(i for i in gitfixes.combine(cfg, store, {}) if i.extra["sha"] == shas[1])
    assert gitfixes.matches(item, ":fuzz") and "applies with fuzz" in item.detail

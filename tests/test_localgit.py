import asyncio
import os
import subprocess
from datetime import datetime, timezone

from dashboard.config import GitConfig, load_config
from dashboard.sources import SourceError, localgit
from dashboard.store import Store

START = datetime(2026, 11, 23, tzinfo=timezone.utc)
END = datetime(2026, 11, 30, tzinfo=timezone.utc)


def git(cwd, *args, email="me@x.org", date="2026-11-25T10:00:00+00:00"):
    env = {**os.environ, "GIT_AUTHOR_NAME": "Me", "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": "Me",
           "GIT_COMMITTER_EMAIL": email, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date,
           "GIT_CONFIG_GLOBAL": "/dev/null", "HOME": str(cwd)}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


def commit(repo, name, text, **kwargs):
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", f"Change {name}: {text.strip()}", **kwargs)


def make(tmp_path):
    """tool: pushed to a remote, then one more commit and an uncommitted change; other: someone else's work."""
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    tool = tmp_path / "tool"
    git(tmp_path, "clone", "-q", str(remote), str(tool))
    git(tool, "config", "user.email", "me@x.org")
    git(tool, "checkout", "-q", "-b", "main")
    commit(tool, "a.c", "one\n", date="2026-11-10T10:00:00+00:00")  # before the period
    git(tool, "push", "-q", "-u", "origin", "main")
    commit(tool, "b.c", "two\n")
    commit(tool, "c.c", "three\n", email="other@x.org")  # not mine
    git(tool, "checkout", "-q", "-b", "topic")
    commit(tool, "d.c", "four\n", email="old@me.org", date="2026-11-26T10:00:00+00:00")  # another email of mine
    git(tool, "checkout", "-q", "main")
    (tool / "a.c").write_text("one, changed\n")
    (tool / "new.txt").write_text("untracked\n")
    return tool


def test_the_tab(tmp_path):
    tool = make(tmp_path)
    (tmp_path / "plain").mkdir()
    items = asyncio.run(localgit.fetch(GitConfig(repos=[str(tool), str(tmp_path / "plain"), str(tool)])))
    assert len(items) == 2  # the same path twice: once
    repo, plain = items
    assert repo.title == "tool" and repo.priority == "main" and repo.status == "1 changed, 2 unpushed"
    assert repo.extra["changed"] == ["a.c"] and repo.extra["untracked"] == 1 and not repo.attention
    assert "tracking origin/main" in repo.detail and "Last commit: Change c.c: three" in repo.detail
    assert plain.status == "not a git repository" and plain.attention


def test_my_commits_for_the_report(tmp_path):
    tool = make(tmp_path)
    acts = asyncio.run(localgit.activity(GitConfig(repos=[str(tool)]), START, END))
    assert [(a.key, a.ref, a.text, a.commits) for a in acts] == [
        (f"git:{localgit.display(tool)}", "tool", "1 commit", ["Change b.c: two"])]
    acts = asyncio.run(localgit.activity(GitConfig(repos=[str(tool)], emails=["old@me.org"]), START, END))
    assert acts[0].text == "2 commits" and acts[0].commits == ["Change b.c: two", "Change d.c: four"]  # topic too
    assert acts[0].title.endswith("remote.git")
    assert asyncio.run(localgit.activity(GitConfig(repos=[str(tmp_path / "gone")]), START, END)) == []


def test_show_and_the_settings_test(tmp_path):
    tool = make(tmp_path)
    text = asyncio.run(localgit.show(tool))
    assert text.startswith(f"Repository {localgit.display(tool)}") and "-one\n+one, changed" in text
    assert "--- latest 15 commits ---" in text and "Change c.c: three" in text
    assert "@@ -1 +1 @@" in asyncio.run(localgit.show(tool, context=0))
    assert asyncio.run(localgit.test(GitConfig(repos=[str(tool)]))).startswith("1 repositories")
    try:
        asyncio.run(localgit.test(GitConfig(repos=[str(tool), str(tmp_path)])))
    except SourceError as exc:
        assert "Not git repositories" in str(exc)
    else:
        raise AssertionError("a plain directory passed")


def test_the_git_tab_and_enter(monkeypatch, tmp_path):
    from dashboard import app as app_module
    from dashboard.app import Dashboard
    from dashboard.viewer import ViewerScreen

    tool = make(tmp_path)
    cfg = load_config(tmp_path / "config.toml")
    cfg.git.repos = [str(tool)]
    # Only the Git source: nothing else may reach osc, Jira or the real kernel-source.
    cfg.obs.user, cfg.jira.token, cfg.bugzilla.api_key = "", "", ""
    cfg.kernel.repo = str(tmp_path / "no-kernel-source")
    subjects = []

    class Recorder(ViewerScreen):
        def __init__(self, title, subject, *args, **kwargs):
            super().__init__(title, subject, *args, **kwargs)
            subjects.append((title, subject, kwargs.get("remake") or args[2]))

    monkeypatch.setattr(app_module, "ViewerScreen", Recorder)
    app = Dashboard(cfg, Store(":memory:"))

    async def run():
        async with app.run_test(size=(180, 45)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("0")
            await pilot.pause()
            assert app.query_one("TabbedContent").active == "git"
            assert str(app.table("git").get_row_at(0)[1]) == localgit.display(tool)
            await pilot.press("enter")
            await pilot.pause()
            await app.workers.wait_for_complete()
            title, subject, remake = subjects[0]
            assert title == localgit.display(tool) and subject.kind == "git" and "+one, changed" in subject.text
            assert "@@ -1 +1 @@" in await remake(0)

    asyncio.run(run())


def test_adding_a_repository_in_settings(monkeypatch, tmp_path):
    from pathlib import Path

    from textual.app import App
    from textual.widgets import Button, Input

    from dashboard import settings
    from dashboard.screens import GitRepoPicker, RepoTree, SettingsScreen

    home = tmp_path / "home"
    for name in ("plain", "proj", ".hidden"):
        (home / name).mkdir(parents=True)
    git(home / "proj", "init", "-q")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    path = tmp_path / "config.toml"
    path.write_text('[git]\nrepos = ["~/old"]\n')

    class Host(App):
        def on_mount(self):
            self.push_screen(SettingsScreen(path))

    async def run():
        app = Host()
        async with app.run_test(size=(160, 50)) as pilot:
            await pilot.pause()
            app.screen.pick_git_repo()
            await pilot.pause(0.3)
            picker = app.screen
            assert isinstance(picker, GitRepoPicker)
            tree = picker.query_one(RepoTree)
            names = [str(child.label) for child in tree.root.children]
            assert names[0].startswith("plain") and names[1].startswith("proj") and len(names) == 2  # no .hidden
            assert "git" in str(tree.render_label(tree.root.children[1], tree.rich_style, tree.rich_style))
            add = picker.query_one("#git-add", Button)
            await pilot.press("down")  # plain
            await pilot.pause()
            assert picker.current == home / "plain" and add.disabled
            await pilot.press("ctrl+s")  # not a repository: nothing happens
            await pilot.pause()
            assert app.screen is picker
            await pilot.press("down")  # proj
            await pilot.pause()
            assert picker.current == home / "proj" and not add.disabled
            await pilot.press("ctrl+s")
            await pilot.pause()
            field = app.screen.query_one("#git--repos", Input)
            assert field.value == "~/old, ~/proj"
            # Typing a path: the same repository again isn't added twice.
            app.screen.pick_git_repo()
            await pilot.pause(0.3)
            app.screen.query_one("#git-path", Input).value = str(home / "proj")
            app.screen.query_one("#git-path", Input).focus()
            await pilot.press("enter")
            await pilot.pause()
            assert not app.screen.query_one("#git-add", Button).disabled
            await pilot.press("ctrl+s")
            await pilot.pause()
            assert field.value == "~/old, ~/proj"
            app.screen.action_save()
            await pilot.pause()
            assert settings.read_raw(path)["git"]["repos"] == ["~/old", "~/proj"]

    asyncio.run(run())


def test_the_report_shows_the_count_and_the_ai_gets_the_subjects(tmp_path, monkeypatch):
    from dashboard import ai, report

    tool = make(tmp_path)
    cfg = load_config(tmp_path / "config.toml")
    cfg.git.repos = [str(tool)]
    cfg.obs.user, cfg.jira.token, cfg.bugzilla.api_key, cfg.github.accounts = "", "", "", []
    period = report.Period(START.astimezone())
    text, errors = asyncio.run(report.generate(cfg, Store(":memory:"), period))
    assert errors == [] and "- [tool]" in text and "  1 commit\n" in text and "Change b.c" not in text

    prompts = []

    async def write(cfg, items, progress=None):
        prompts.extend(prompt for _, prompt in items)
        return {}, []

    monkeypatch.setattr(ai, "write_descriptions", write)
    cfg.ollama.model = "m"
    cfg.kernel.repo = str(tmp_path / "no-kernel-source")
    asyncio.run(report.generate(cfg, Store(":memory:"), period, use_ai=True))
    assert "My commits this period (subjects, oldest first):\n- Change b.c: two" in prompts[0]
    assert "Recorded activity this period:\n- 1 commit" in prompts[0]

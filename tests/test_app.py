import asyncio
import re
from pathlib import Path

import pytest
from textual.widgets import DataTable, Input, TabbedContent, TextArea

from dashboard import app as app_module
from dashboard import report
from dashboard.config import BugzillaConfig, Config, JiraConfig, ObsConfig, ReportConfig
from dashboard.models import Activity, Item
from dashboard.sources import SourceError
from dashboard.store import Store


async def fake_bugzilla(cfg):
    return [
        Item(source="bugzilla", id="1", title="[ECO] Needs info", status="NEW", attention=True, url="https://bz/1"),
        Item(source="bugzilla", id="2", title="Quiet bug", status="NEW", url="https://bz/2"),
    ]


async def failing_obs(cfg):
    raise SourceError("OBS: boom")


async def failing_obs_activity(cfg, start, end):
    raise SourceError("OBS: boom")


async def fake_bugzilla_activity(cfg, start, end):
    return [Activity("bugzilla:1", "Bug 1", "[ECO] Needs info", start.isoformat(), "Commented")]

def spinning(label) -> bool:
    """A spinner frame in a tab label, e.g. "CVEs (3, ⠹)"."""
    from dashboard.widgets import SPINNER

    return any(frame in str(label) for frame in SPINNER)



@pytest.fixture
def dashboard(monkeypatch, tmp_path):
    monkeypatch.setitem(app_module.SOURCES, "bugzilla", ("Bugzilla", fake_bugzilla))
    monkeypatch.setitem(app_module.SOURCES, "obs", ("OBS", failing_obs))
    monkeypatch.setitem(report.ACTIVITY_SOURCES, "bugzilla", fake_bugzilla_activity)
    monkeypatch.setitem(report.ACTIVITY_SOURCES, "obs", failing_obs_activity)
    config = Config(
        bugzilla=BugzillaConfig(email="me@example.com", api_key="k"),
        jira=JiraConfig(token=""),  # disabled
        obs=ObsConfig(user="me"),
        report=ReportConfig(name="Me", dir=str(tmp_path)),
        path=Path("/nonexistent/config.toml"),
    )
    store = Store(":memory:")
    return app_module.Dashboard(config, store), store


def test_refresh_pin_and_topics(dashboard):
    asyncio.run(run_refresh_pin_and_topics(*dashboard))


async def run_refresh_pin_and_topics(app, store):
    async with app.run_test() as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        # Attention items show up in the overview; the failing source doesn't break anything.
        overview = app.query_one("#table-overview", DataTable)
        assert overview.row_count == 1
        assert app.state["obs"] == "error"
        assert app.state["jira"] == "off"
        assert store.load_cache("bugzilla") is not None
        # Brackets in remote text must not be eaten as markup.
        assert "[ECO] Needs info" in str(app.query_one("#detail-text").render())

        # Pinning the quiet bug adds it to the overview.
        await pilot.press("2", "down", "p")
        assert store.annotation("bugzilla:2")[0]
        assert overview.row_count == 2

        # Create a topic, then make it active so it appears in the overview.
        await pilot.press("6", "n")
        await pilot.pause()
        app.screen.query_one(Input).value = "My topic"
        app.screen.query_one(TextArea).text = "notes here"
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert [t.title for t in store.topics()] == ["My topic"]
        await pilot.press("s")
        assert store.topics()[0].status == "active"
        assert overview.row_count == 3

        # Delete it again.
        await pilot.press("x", "y")
        await pilot.pause()
        assert store.topics() == []


def test_journal_and_weekly_report(dashboard):
    asyncio.run(run_journal_and_weekly_report(*dashboard))


async def run_journal_and_weekly_report(app, store):
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        # Log work on the highlighted bug (bug 1 is first in the Bugzilla tab).
        await pilot.press("2", "j")
        await pilot.pause()
        app.screen.query_one(Input).value = "Bisected the regression"
        app.screen.query_one("#rating").query("RadioButton")[2].value = True  # RED
        await pilot.press("enter")
        await pilot.pause()
        (entry,) = store.journal()
        assert (entry.item_ref, entry.rating, entry.text) == ("Bug 1", "RED", "Bisected the regression")

        # Ask for this week's report (w alone means last week): it combines
        # the activity and the journal entry.
        await pilot.press("W")
        await pilot.pause()
        app.screen.query_one(Input).value = "this"
        await pilot.press("enter")
        await pilot.pause()
        await app.screen.workers.wait_for_complete()
        await pilot.pause()
        screen = app.screen
        text = screen.editor.text
        assert "[RED]\n\n- [Bug 1] [ECO] Needs info\n  Commented\n  Bisected the regression\n" in text

        # Edit and save; the file is what gets mailed.
        screen.editor.text = text + "\nHand-written addition\n"
        await pilot.press("ctrl+s")
        assert screen.path.read_text().endswith("Hand-written addition\n")
        assert screen.path.name == f"weekly-report-{report.parse_period('this').label}.txt"

        # Reopening loads the saved draft instead of regenerating it.
        await pilot.press("escape", "W")
        await pilot.pause()
        app.screen.query_one(Input).value = "this"
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen.editor.text.endswith("Hand-written addition\n")

        # w is last week's report, which has nothing from this week's journal.
        await pilot.press("escape", "w")
        await app.screen.workers.wait_for_complete()
        await pilot.pause()
        assert app.screen.period == report.parse_period("last")
        assert "Bisected the regression" not in app.screen.editor.text


def test_cve_problems_stay_on_the_cves_tab(dashboard, tmp_path):
    app, store = dashboard
    (tmp_path / ".git").mkdir()
    app.config.kernel.repo, app.config.kernel.user = str(tmp_path), "me"

    async def run():
        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            app.cve_problems = ["can't resolve the git server's name: is the VPN up? (ssh: …)"]
            app.state["cves"] = "12:05, 1 problem"
            await pilot.press("5")
            await pilot.pause()
            shown = str(app.query_one("#detail-text").render())
            assert "Last CVE check (12:05, 1 problem):" in shown and "is the VPN up?" in shown
            await pilot.press("1")
            await pilot.pause()
            assert "Last CVE check" not in str(app.query_one("#detail-text").render())

    asyncio.run(run())


def test_cve_check_shows_progress(dashboard, tmp_path, monkeypatch):
    app, store = dashboard
    (tmp_path / ".git").mkdir()
    app.config.kernel.repo, app.config.kernel.user = str(tmp_path), "me"
    gates = [asyncio.Event(), asyncio.Event()]
    calls = []

    async def slow_update(cfg, store, cves, force=False, progress=None, **kw):
        calls.append(force)
        progress("git fetch origin…", 0, 3)
        await gates[0].wait()
        progress("check-kernel-fix CVE-1 (1 of 1)…", 1, 3)
        await gates[1].wait()
        return []

    monkeypatch.setattr(app_module.kernel, "update", slow_update)
    shown = []

    async def run():
        async with app.run_test() as pilot:
            original = app.notify
            app.notify = lambda message, **kw: (shown.append(message), original(message, **kw))
            for _ in range(100):  # the check starts by itself after the Bugzilla refresh
                if calls:
                    break
                await pilot.pause(0.01)
            await pilot.pause()
            bar = app.query_one("#jobs")
            assert bar.has_class("busy")
            assert re.search(r"^[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏] CVE check: git fetch origin…", str(app.query_one("#job-text").render()))
            assert spinning(app.query_one(TabbedContent).get_tab("cves").label)
            await pilot.press("c")  # already running: not started twice
            assert calls == [False] and any("already running" in m for m in shown)
            gates[0].set()
            await pilot.pause(0.05)
            assert "check-kernel-fix CVE-1 (1 of 1)" in str(app.query_one("#job-text").render())
            assert app.query_one("#job-bar").progress == 1 and app.query_one("#job-bar").total == 3
            gates[1].set()
            await pilot.pause(0.05)
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not bar.has_class("busy")
            assert not spinning(app.query_one(TabbedContent).get_tab("cves").label)

    asyncio.run(run())


def test_choice_and_confirm_lists():
    from textual.app import App
    from textual.widgets import OptionList

    from dashboard.screens import ChoiceScreen, ConfirmScreen

    app = App()
    results = []

    async def run():
        async with app.run_test(size=(120, 30)) as pilot:
            choices = [("1", "drivers/accel/amdxdna/aie2_error.c"), ("2", "drivers/accel/amdxdna/aie2_message.c"),
                       ("3", "drivers/accel/amdxdna/aie2_pci.c")]
            app.push_screen(ChoiceScreen("Which file?", choices, "2"), results.append)
            await pilot.pause()
            options = app.screen.query_one(OptionList)
            assert options.option_count == 3 and options.highlighted == 1  # the default
            assert app.screen.styles.align_horizontal == "center"  # not stuck in a corner
            await pilot.press("down", "enter")  # arrows and Enter
            app.push_screen(ChoiceScreen("Again?", choices, "1"), results.append)
            await pilot.pause()
            await pilot.press("2")  # a key picks directly
            app.push_screen(ConfirmScreen("Delete it?"), results.append)
            await pilot.pause()
            assert app.screen.query_one(OptionList).highlighted == 0  # "No" first
            await pilot.press("enter")
            app.push_screen(ConfirmScreen("Delete it?"), results.append)
            await pilot.pause()
            await pilot.press("y")
            await pilot.pause()

    asyncio.run(run())
    assert results == ["3", "2", False, True]


def test_other_screens_show_only_their_own_keys(monkeypatch, tmp_path):
    import asyncio

    from textual.widgets import Footer

    from dashboard import screens
    from dashboard.app import Dashboard
    from dashboard.config import load_config
    from dashboard.store import Store

    class SlowPorter:
        def __init__(self, cfg, branch, ui, *args, **kwargs):
            self.ui = ui

        async def backport(self, commits):
            await asyncio.sleep(60)

        async def summary(self):
            return []

        def close(self):
            pass

    monkeypatch.setattr(screens.backport, "Backporter", SlowPorter)
    app = Dashboard(load_config(tmp_path / "config.toml"), Store(":memory:"))
    started = []
    monkeypatch.setattr(app, "action_check_cves", lambda: started.append("cves"))

    def footer_keys():
        footer = app.screen.query_one(Footer)
        return {key.action for key in footer.query("FooterKey")}

    async def run():
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            main = footer_keys()
            app.push_screen(screens.BackportScreen(app.config, {"branch": "SL-16.0", "commits": ["x"],
                                                                "refs": "", "mainline": ""}))
            await pilot.pause()
            inside = footer_keys()
            await pilot.press("c", "q")  # main-window keys: nothing happens
            await pilot.pause()
            assert app.is_running and isinstance(app.screen, screens.BackportScreen)
            app.screen.workers.cancel_all()
            return main, inside

    main, inside = asyncio.run(run())
    assert {"check_cves", "backport", "quit"} <= main
    assert inside <= {"close", "command_palette", "show_errors"} and "close" in inside  # ^p is Textual's own
    assert started == []


def test_ask_ai_prompt_is_inline(monkeypatch, tmp_path):
    import asyncio

    from dashboard import screens
    from dashboard.app import Dashboard
    from dashboard.config import load_config
    from dashboard.store import Store

    got = []

    class AskingPorter:
        def __init__(self, cfg, branch, ui, *args, **kwargs):
            self.ui = ui

        async def backport(self, commits):
            while question := await self.ui.prompt("Ask about this backport:"):
                got.append(question)
                self.ui.log(f"answer to {question}")
            got.append("done")
            return []

        async def summary(self):
            return []

        def close(self):
            pass

    monkeypatch.setattr(screens.backport, "Backporter", AskingPorter)
    app = Dashboard(load_config(tmp_path / "config.toml"), Store(":memory:"))

    async def run():
        async with app.run_test(size=(120, 30)) as pilot:
            app.push_screen(screens.BackportScreen(app.config, {"branch": "SL-16.0", "commits": ["x"],
                                                                "refs": "", "mainline": ""}))
            await pilot.pause()
            screen = app.screen
            box = screen.query_one("#prompt-box")
            assert box.display and app.focused.id == "prompt"  # under the log, not a popup
            await pilot.press(*"why", "enter")
            await pilot.pause()
            assert app.screen is screen and box.display
            await pilot.press("escape")  # done asking; doesn't offer to abort
            for _ in range(50):
                if not screen.running:
                    break
                await pilot.pause(0.02)
            assert app.screen is screen and not box.display
            text = "\n".join(str(line.text) for line in screen.query_one(screens.RichLog).lines)
            assert "answer to why" in text

    asyncio.run(run())
    assert got == ["why", "done"]


def test_mark_as_handled(monkeypatch, tmp_path):
    import asyncio

    from textual.widgets import Footer, TabbedContent

    from dashboard import app as app_mod
    from dashboard.app import Dashboard
    from dashboard.config import load_config
    from dashboard.screens import ConfirmScreen
    from dashboard.store import Store

    store = Store(":memory:")
    store.set_cve_assignment({"CVE-2026-1": {"bug": "11", "title": "VUL-0: CVE-2026-1: kernel: x"}})
    states = {"SL-16.0": "merged", "SL-16.1": "needed"}
    handed = []

    async def update(cfg, store_, cves, force=False, progress=None, **kw):
        assert force and list(cves) == ["CVE-2026-1"]  # checked again first
        store_.set_cve_branches("CVE-2026-1", [{"branch": b, "state": s} for b, s in states.items()])
        return []

    async def hand_back(cfg, bug):
        handed.append(bug)

    monkeypatch.setattr(app_mod.kernel, "update", update)
    monkeypatch.setattr(app_mod.kernel, "hand_back", hand_back)
    cfg = load_config(tmp_path / "config.toml")
    app = Dashboard(cfg, store)
    monkeypatch.setattr(app, "refresh_source", lambda name: None)
    notes = []
    monkeypatch.setattr(app, "notify", lambda message, **kw: notes.append(message))

    def footer_actions():
        return {key.action for key in app.screen.query_one(Footer).query("FooterKey")}

    async def run():
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            assert "mark_handled" not in footer_actions()  # only on the CVEs tab
            app.query_one(TabbedContent).active = "cves"
            for _ in range(50):  # the footer redraws after the tab switch
                if "mark_handled" in footer_actions():
                    break
                await pilot.pause(0.02)
            assert "mark_handled" in footer_actions()
            await pilot.press("h")  # SL-16.1 still needed: refused
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert handed == [] and any("SL-16.1 needed" in n for n in notes)  # (other toasts may come too)
            states["SL-16.1"] = "pushed"
            await pilot.press("h")
            for _ in range(100):
                if isinstance(app.screen, ConfirmScreen):
                    break
                await pilot.pause(0.02)
            assert isinstance(app.screen, ConfirmScreen)
            await pilot.press("y")
            await app.workers.wait_for_complete()
            await pilot.pause()

    asyncio.run(run())
    assert handed == ["11"]
    row = store.cve("CVE-2026-1")
    assert row["mine"] == 0 and row["handled_at"]
    assert any("handed back" in n for n in notes)


def test_overview_shows_deadlines(monkeypatch, tmp_path):
    import asyncio
    from datetime import date, timedelta

    from dashboard.app import Dashboard
    from dashboard.config import load_config
    from dashboard.models import Item
    from dashboard.store import Store

    soon = (date.today() + timedelta(days=2)).isoformat()
    later = (date.today() + timedelta(days=30)).isoformat()
    store = Store(":memory:")
    store.save_cache("bugzilla", [
        Item("bugzilla", "5", "No deadline", attention=True, extra={"needinfo": True, "deadline": ""}),
        Item("bugzilla", "6", "Due soon", attention=True, extra={"needinfo": True, "deadline": soon}),
    ])
    store.set_cve_assignment({"CVE-2026-1001": {"bug": "7", "title": "VUL-0: CVE-2026-1001: x", "deadline": later}})
    store.set_cve_branches("CVE-2026-1001", [{"branch": "SL-16.0", "state": "needed"}])
    app = Dashboard(load_config(tmp_path / "config.toml"), store)
    monkeypatch.setattr(app, "action_refresh", lambda: None)

    async def run():
        async with app.run_test(size=(180, 40)) as pilot:
            await pilot.pause()
            table = app.table("overview")
            return [(str(table.get_row_at(i)[2]), str(table.get_row_at(i)[4])) for i in range(table.row_count)]

    rows = asyncio.run(run())
    assert rows == [("6", f"{soon} in 2d"), ("CVE-2026-1001", f"{later} in 30d"), ("5", "")]


def test_report_screen_shows_kernel_info(monkeypatch, tmp_path):
    import asyncio
    from datetime import date

    from textual.app import App
    from textual.widgets import TextArea

    from dashboard import report, screens
    from dashboard.config import load_config
    from dashboard.store import Store

    async def generate(config, store, period, use_ai=False, progress=None, kernel_info=None, facts=None):
        if use_ai and kernel_info:
            kernel_info("kernel-source commits passed to the AI\n[PED-7] Feature\n  - i2c: x [SL-16.1 (merged)]")
        return ("AI draft" if use_ai else "plain draft"), []

    monkeypatch.setattr(report, "generate", generate)
    cfg = load_config(tmp_path / "config.toml")
    cfg.report.dir = str(tmp_path / "reports")
    cfg.ollama.model = "m"
    period = report.parse_period("2026-W48", date(2026, 11, 30))
    app = App()

    async def run():
        async with app.run_test(size=(160, 40)) as pilot:
            screen = screens.ReportScreen(cfg, Store(":memory:"), period)
            app.push_screen(screen)
            await pilot.pause()
            pane = screen.query_one("#kernel-pane")
            assert not pane.has_class("shown")  # plain draft: nothing passed to an AI
            await pilot.press("ctrl+g")
            await pilot.pause()
            await pilot.press("y")  # rewrite with AI? yes
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert pane.has_class("shown") and pane.display
            assert "- i2c: x [SL-16.1 (merged)]" in screen.query_one("#kernel-info", TextArea).text
            assert screen.editor.text == "AI draft"  # the info isn't in the report itself
            await pilot.press("ctrl+k")
            assert not pane.has_class("shown")
            await pilot.press("ctrl+k")
            assert pane.has_class("shown")

    asyncio.run(run())


def test_backport_errors_are_kept_for_later(monkeypatch, tmp_path):
    """Error popups go away and can't be copied: E lists them, and they're printed on exit."""
    import asyncio

    from textual.widgets import TextArea

    from dashboard import screens
    from dashboard.app import Dashboard
    from dashboard.config import load_config
    from dashboard.store import Store

    class FailingPorter:
        def __init__(self, cfg, branch, ui, *args, **kwargs):
            pass

        async def backport(self, commits):
            raise screens.backport.BackportError("Rebasing SL-16.0-for-next failed at abc123")

        def close(self):
            pass

    monkeypatch.setattr(screens.backport, "Backporter", FailingPorter)
    app = Dashboard(load_config(tmp_path / "config.toml"), Store(":memory:"))

    async def run():
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            app.notify("Something broke", title="OBS", severity="error")
            app.notify("just so you know")  # not an error: not kept
            app.push_screen(screens.BackportScreen(app.config, {"branch": "SL-16.0", "commits": ["x"],
                                                                "refs": "", "mainline": ""}))
            await pilot.pause(0.3)
            await pilot.press("E")  # works on the backport screen too
            await pilot.pause()
            assert isinstance(app.screen, screens.ViewScreen)
            return app.screen.query_one(TextArea).text

    shown = asyncio.run(run())
    assert len(app.errors) == 2
    assert "OBS: Something broke" in shown
    assert "Backport to SL-16.0: Rebasing SL-16.0-for-next failed at abc123" in shown
    assert "just so you know" not in shown


def test_the_backport_screen_shows_what_it_is_doing(monkeypatch, tmp_path):
    import asyncio

    from textual.widgets import Static

    from dashboard import screens
    from dashboard.app import Dashboard
    from dashboard.config import load_config
    from dashboard.store import Store

    class SlowPorter:
        def __init__(self, cfg, branch, ui, *args, **kwargs):
            self.ui = ui

        async def backport(self, commits):
            self.ui.log("git fetch origin…")
            await asyncio.sleep(60)

        def close(self):
            pass

    monkeypatch.setattr(screens.backport, "Backporter", SlowPorter)
    app = Dashboard(load_config(tmp_path / "config.toml"), Store(":memory:"))

    async def run():
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            screen = screens.BackportScreen(app.config, {"branch": "SL-16.0", "commits": ["x"], "refs": "",
                                                         "mainline": ""})
            app.push_screen(screen)
            await pilot.pause(0.5)
            bar = screen.query_one("#activity", Static)
            working = bar.has_class("busy"), str(bar.render())
            app.push_screen(screens.ChoiceScreen("Which?", [("a", "a")], "a"))  # waiting for me: hidden
            await pilot.pause(0.5)
            waiting = bar.has_class("busy")
            screen.workers.cancel_all()
            return working, waiting

    (busy, text), waiting = asyncio.run(run())
    assert busy and "git fetch origin…" in text and "(total 0:00)" in text
    assert not waiting


def test_asking_the_ai_to_change_the_report(monkeypatch, tmp_path):
    """After an AI write, a prompt under the report: the model's revision replaces the draft, ctrl+z undoes it."""
    import asyncio
    from datetime import date

    from textual.app import App
    from textual.widgets import Input

    from dashboard import ai, report, screens
    from dashboard.config import load_config
    from dashboard.store import Store

    async def generate(config, store, period, use_ai=False, progress=None, kernel_info=None, facts=None):
        if use_ai and facts:
            facts("Item: [Bug 1] Crash\nMy notes: fixed the crash in SL-16.1")
        return ("AI draft\n" if use_ai else "plain draft\n"), []

    asked = []

    class FakeReviser:
        def __init__(self, cfg, facts="", width=76, transport=None):
            asked.append(("facts", facts))

        async def revise(self, text, request):
            asked.append((text, request))
            if request == "break":
                raise ai.SourceError("Ollama: cannot reach it")
            return text.upper()

    monkeypatch.setattr(report, "generate", generate)
    monkeypatch.setattr(ai, "Reviser", FakeReviser)
    cfg = load_config(tmp_path / "config.toml")
    cfg.report.dir = str(tmp_path / "reports")
    cfg.ollama.model = "m"
    period = report.parse_period("2026-W48", date(2026, 11, 30))
    app = App()

    async def run():
        async with app.run_test(size=(160, 40)) as pilot:
            screen = screens.ReportScreen(cfg, Store(":memory:"), period)
            app.push_screen(screen)
            await pilot.pause()
            box = screen.query_one("#ask-box")
            assert not box.has_class("shown")  # plain draft: no prompt until asked for (ctrl+a)
            await pilot.press("ctrl+g", "y")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert box.has_class("shown") and app.focused is screen.query_one("#ask", Input)
            await pilot.press(*"shorter", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert screen.editor.text == "AI DRAFT\n"
            await pilot.press(*"break", "enter")  # a failure leaves the draft as it was
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert screen.editor.text == "AI DRAFT\n"
            screen.editor.focus()
            await pilot.press("ctrl+z")
            assert screen.editor.text == "AI draft\n"  # the change was one undo step
            screen.query_one("#ask", Input).focus()
            await pilot.press("escape")  # hides the prompt, doesn't close the report
            await pilot.pause()
            assert not box.has_class("shown") and app.screen is screen

    asyncio.run(run())
    assert asked[0] == ("facts", "Item: [Bug 1] Crash\nMy notes: fixed the crash in SL-16.1")
    assert asked[1:] == [("AI draft\n", "shorter"), ("AI DRAFT\n", "break")]

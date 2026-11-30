import asyncio
from pathlib import Path

import pytest
from textual.widgets import DataTable, Input, TextArea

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

"""The Textual application."""

from __future__ import annotations

import argparse
import asyncio
import sys
import traceback
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from rich.text import Text
from textual import events, work
from textual.worker import Worker, WorkerState
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.containers import VerticalScroll
from textual.content import Content
from textual.widgets import DataTable, Footer, Header, Input, Static, TabbedContent, TabPane

from dashboard import askpass, backport, doctor, locks, logs, mail, report, settings
from dashboard.config import CONFIG_PATH, DATA_DIR, Config, load_config
from dashboard.models import TOPIC_STATUSES, Item, JournalEntry, Topic, report_label
from dashboard.screens import (
    BackportDialog, BackportScreen, ConfirmScreen, JournalScreen, NoteScreen, PasswordScreen, PeriodScreen,
    ReportScreen, SentReportsScreen, SettingsScreen, TopicScreen, ViewScreen,
)
from dashboard.sources import SourceError, bugzilla, github, gitfixes, jira, kernel, localgit, obs
from dashboard.store import Store
from dashboard.review import Subject
from dashboard.viewer import ViewerScreen
from dashboard.widgets import SPIN_INTERVAL, JobBar, spinner_frame

SOURCES = {
    "bugzilla": ("Bugzilla", bugzilla.fetch),
    "jira": ("Jira", jira.fetch),
    "obs": ("OBS", obs.fetch),
    "github": ("GitHub", github.fetch),
    "git": ("Git", localgit.fetch),
}
LATE_TABS = ("github", "git")  # sources whose tab comes after the kernel tabs (keeps 1-8 as they were)
AUTO_REFRESH_SECONDS = 15 * 60
# The CVE check fetches kernel-source and is heavier, so it follows Bugzilla
# refreshes at most this often (or on demand with "c").
CVE_RECHECK_SECONDS = 60 * 60
TITLE_WIDTH = 70
JOURNAL_WEEKS = 5  # how far back the Journal tab reaches
RATING_STYLES = {"GREEN": "bold green", "YELLOW": "bold yellow", "RED": "bold red"}

DISABLED_HINTS = {
    "bugzilla": "Press S and set your email and API key (or keep the key in ~/.bugzillarc).",
    "jira": "Press S and set a Jira personal access token (or export JIRA_TOKEN).",
    "obs": "Press S and set your OBS user, or configure osc.",
    "git": "Press S, Git repos, and add the paths of your local repositories.",
    "github": "Press S, GitHub, and add your GitHub account(s); log in to each once with `gh auth login`.",
}


def short_time(iso: str) -> str:
    """Render an ISO timestamp as a compact local date/time."""
    if not iso:
        return ""
    try:
        ts = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return iso[:16]
    if ts.tzinfo:
        ts = ts.astimezone()
    if ts.date() == datetime.now().date():
        return ts.strftime("%H:%M")
    return ts.strftime("%Y-%m-%d")


def truncate(text: str, width: int = TITLE_WIDTH) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


# Actions that belong to one tab; their keys are hidden and dead elsewhere.
TAB_ACTIONS = {"mark_handled": "cves", "check_gitfixes": "gitfixes", "select_fix": "gitfixes",
               "hide_fix": "gitfixes", "filter_fixes": "gitfixes", "next_category": "gitfixes",
               "toggle_report_repo": "github"}


class FilterInput(Input):
    """A filter above a table: Enter or Esc goes back to the table."""

    BINDINGS = [Binding("escape,enter", "leave", "Back to the list")]

    def action_leave(self) -> None:
        self.app.active_table().focus()


class CommitTable(DataTable):
    """A list whose rows can be shown in the patch viewer (git-fixes and CVEs: the commit; GitHub: the issue
    or pull request): Enter or a double click."""

    BINDINGS = [Binding("enter", "app.view_commit", "View")]

    def on_click(self, event: events.Click) -> None:
        # Not RowSelected: that also comes from a single click on the current row.
        if event.chain == 2 and event.style.meta.get("row", -1) >= 0:
            self.app.action_view_commit()


def relabel(tab, text: str) -> None:
    """Set a tab's label. Only the spinner frame changed (same width): just redraw it, since a real
    relabel makes the tab row animate its underline, which ten times a second never settles."""
    if len(text) == len(tab.label.plain) and text != tab.label.plain:
        tab._label = Content.from_text(text)
        Static.update(tab, tab._label)
    elif text != tab.label.plain:
        tab.label = text


class Dashboard(App):
    TITLE = "Dashboard"
    CSS = """
    TabbedContent {
        height: 1fr;
    }
    DataTable {
        height: 1fr;
    }
    #gitfix-categories {
        height: auto;
        padding: 0 1;
    }
    #gitfix-status {
        display: none;
        width: 100%;
        padding: 0 1;
        background: $accent;
    }
    #detail {
        height: 14;
        border-top: solid $accent;
        padding: 0 1;
    }
    """
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("r", "refresh", "Refresh"),
        Binding("o", "open", "Open"),
        Binding("p", "pin", "Pin"),
        Binding("e", "edit", "Edit/Note"),
        Binding("n", "new_topic", "New topic"),
        Binding("s", "cycle_status", "Topic status"),
        Binding("j", "journal", "Log work"),
        Binding("w", "report", "Report (last week)"),
        Binding("W", "report_period", "Report for…"),
        Binding("x", "delete", "Delete"),
        Binding("y", "yank", "Copy URL", show=False),
        Binding("c", "check_cves", "Check CVEs"),
        Binding("c", "check_gitfixes", "Check git-fixes"),
        Binding("b", "backport", "Backport"),
        Binding("h", "mark_handled", "Mark handled"),
        Binding("space", "select_fix", "Select"),
        Binding("h", "hide_fix", "Hide/unhide"),
        Binding("slash", "filter_fixes", "Filter"),
        Binding("g", "next_category(1)", "Next category"),
        Binding("G", "next_category(-1)", "Previous category", show=False),
        Binding("R", "toggle_report_repo", "In report?"),
        Binding("S", "settings", "Settings"),
        Binding("D", "doctor", "Doctor"),
        Binding("E", "show_errors", "Errors"),
        Binding("M", "sent_reports", "Mailed reports"),
        Binding("1", "tab('overview')", "Overview", show=False),
        Binding("2", "tab('bugzilla')", "Bugzilla", show=False),
        Binding("3", "tab('jira')", "Jira", show=False),
        Binding("4", "tab('obs')", "OBS", show=False),
        Binding("5", "tab('cves')", "CVEs", show=False),
        Binding("6", "tab('topics')", "Topics", show=False),
        Binding("7", "tab('journal')", "Journal", show=False),
        Binding("8", "tab('gitfixes')", "Git-fixes", show=False),
        Binding("9", "tab('github')", "GitHub", show=False),
        Binding("0", "tab('git')", "Git", show=False),
    ]
    MAIN_ACTIONS = {b.action.split("(")[0] for b in BINDINGS} - {"show_errors"}  # E works on every screen

    def __init__(self, config: Config, store: Store, other_instance: str = "", prompts: bool = False):
        super().__init__()
        self.prompts = prompts  # answer passphrase/password prompts of background commands
        self.askpass: askpass.AskpassServer | None = None
        self.config = config
        self.store = store
        self.other_instance = other_instance  # pid of another running dashboard, if any
        self.errors: list[str] = []  # errors shown in popups: E lists them, and they're printed on exit
        self.items: dict[str, dict[str, Item]] = {name: {} for name in SOURCES}
        self.state: dict[str, str] = {}  # per-source status text for the subtitle
        self.cve_items: dict[str, Item] = {}
        self.cves_checked: datetime | None = None
        self.kernel_lock = asyncio.Lock()  # CVE and git-fixes checks both fetch kernel-source: one at a time
        self.gitfix_items: dict[str, Item] = {}
        self.gitfix_states: dict[str, dict[str, str]] = {}
        self.gitfix_selected: set[str] = set()
        self.gitfix_category = ""  # "": all of them
        self.gitfix_categories: list[str] = [""]  # as shown above the list
        self.gitfix_problems: list[str] = []
        self.gitfixes_checked: datetime | None = None
        self.cve_problems: list[str] = []  # from the last check, shown on the CVEs tab until the next one
        self.refreshing: set[str] = set()  # sources whose refresh hasn't finished
        self.tab_labels: dict[str, str] = {}  # tab labels as populated; spin() adds the spinner while busy
        self.spinning: set[str] = set()
        self.gitfix_check_text = ""
        self.busy_rows: dict[str, set[str]] = {"cves": set(), "gitfixes": set()}  # row keys being checked
        self.busy_marks: dict[str, Text] = {}  # their first cell, after the spinner
        self.obs_password_asked = False
        self.known: set[str] = set()  # sources with real data (fetched or cached), even if empty

    # Layout

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(id="tabs"):
            with TabPane("Overview", id="overview"):
                yield DataTable(id="table-overview")
            for name, (label, _) in SOURCES.items():
                if name in LATE_TABS:
                    continue
                with TabPane(label, id=name):
                    yield DataTable(id=f"table-{name}")
            with TabPane("CVEs", id="cves"):
                yield CommitTable(id="table-cves")
            with TabPane("Topics", id="topics"):
                yield DataTable(id="table-topics")
            with TabPane("Journal", id="journal"):
                yield DataTable(id="table-journal")
            with TabPane("Git-fixes", id="gitfixes"):
                yield FilterInput(id="gitfix-filter", compact=True, placeholder="/ filter (words, category, branch, :clean, :stable, "
                                  ":hidden)  ·  space select  ·  b backport  ·  h hide  ·  g category  ·  c check now")
                yield Static(id="gitfix-categories")
                yield Static(id="gitfix-status", markup=False)  # shown while a check runs
                yield CommitTable(id="table-gitfixes")
            for name in LATE_TABS:
                with TabPane(SOURCES[name][0], id=name):
                    yield CommitTable(id=f"table-{name}")
        with VerticalScroll(id="detail"):
            yield Static(id="detail-text")
        yield JobBar(id="jobs")
        yield Footer()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """The main window's keys work (and show in the footer) only in the main window.

        Other screens (the backport tool, the report, dialogs) list just their own keys,
        and e.g. `c` there doesn't start a CVE check behind them.
        """
        if action in self.MAIN_ACTIONS and len(self.screen_stack) > 1:
            return False
        if action in TAB_ACTIONS or action == "check_cves":  # some keys only mean something on one tab
            try:
                tab = self.query_one(TabbedContent).active
            except Exception:
                return False
            return tab != "gitfixes" if action == "check_cves" else tab == TAB_ACTIONS[action]
        return True

    async def on_mount(self) -> None:
        # Background commands can't use the terminal; their passphrase prompts come here.
        if self.prompts:
            self.askpass = askpass.AskpassServer(self.ask_secret)
            try:
                await self.askpass.start()
            except OSError as exc:
                self.askpass = None
                self.notify(f"Passphrase prompts won't work: {exc}", severity="warning")
        for table in self.query(DataTable):
            table.cursor_type = "row"
            table.zebra_stripes = True
        self.table("overview").add_columns(" ", "Source", "ID", "Status", "Deadline", "Title", "Updated")
        for name in SOURCES:
            third = {"github": "Type", "git": "Branch"}.get(name, "Pri")
            self.table(name).add_columns(" ", "Repository" if name == "git" else "ID", third, "Status", "Title",
                                         "Updated")
        self.table("cves").add_columns(" ", "CVE", "Bug", "CVSS", "Deadline", "Branches", "Title")
        self.table("topics").add_columns(" ", "#", "Status", "Title", "Updated")
        self.table("journal").add_columns("When", "Rating", "Item", "Text")
        self.table("gitfixes").add_columns(" ", "Commit", "Category", "Stable", "Applies", "Branches", "Title", "Upstream")

        for name in SOURCES:
            cached = self.store.load_cache(name)
            if cached:
                fetched, items = cached
                self.items[name] = {i.key: i for i in items}
                self.state[name] = f"cached {short_time(fetched)}"
                self.known.add(name)
        self.populate_all()
        self.update_gitfix_states()
        self.action_refresh()
        self.set_interval(AUTO_REFRESH_SECONDS, self.action_refresh)
        self.set_interval(SPIN_INTERVAL, self.spin)
        for problem in self.config.problems:
            self.notify(problem, title="Config problem", severity="error", timeout=30)
        self.startup_check()
        if self.other_instance:
            self.notify(f"Another dashboard is running (pid {self.other_instance}). Two at once can get in each "
                        "other's way; backports to the same branch are refused.", severity="warning", timeout=20)

    async def on_unmount(self) -> None:
        if self.askpass:
            await self.askpass.stop()
            askpass.stop_own_agent()

    # Passphrases and passwords

    async def ask_secret(self, prompt: str, why: str = "") -> str | None:
        """Show a passphrase/password dialog; the answer, or None when cancelled."""
        answer: asyncio.Future = asyncio.get_running_loop().create_future()
        self.push_screen(PasswordScreen(prompt, askpass.is_secret(prompt), why),
                         lambda value: answer.done() or answer.set_result(value))
        return await answer

    @work(group="obs-password", exclusive=True, exit_on_error=False)
    async def ask_obs_password(self) -> None:
        cfg = self.config.obs
        host = cfg.apiurl.split("://", 1)[-1].rstrip("/")
        password = await self.ask_secret(f"Password for {cfg.user} on {host}:",
                                         why="osc's stored OBS password has expired.")
        if not password:
            self.notify("Not asked again until you refresh (r).", title="OBS")
            return
        self.jobs.start("obs-password", "OBS", "checking the password…")
        try:
            await obs.store_password(cfg, password)
        except SourceError as exc:
            self.notify(str(exc), title="OBS", severity="error", timeout=20)
            self.obs_password_asked = False  # ask again on the next refresh
        else:
            self.notify("osc has its password again.", title="OBS")
            self.refreshing.add("obs")
            self.refresh_source("obs")
        finally:
            self.jobs.finish("obs-password")

    # Doctor: is the setup in working order?

    @work(group="doctor", exclusive=True, exit_on_error=False)
    async def startup_check(self) -> None:
        """The quick checks (no service logins); speak up only if something is wrong."""
        findings = await doctor.run_checks(self.config, full=False)
        doctor.log_findings(findings)
        bad = [f for f in findings if f.status != "ok" and f.area != "config"]  # config: already shown
        if bad:
            lines = "\n".join(f"{doctor.SYMBOLS[f.status]} {f.area}: {f.message}" for f in bad[:4])
            more = f"\n… and {len(bad) - 4} more" if len(bad) > 4 else ""
            self.notify(f"{lines}{more}\nPress D for the full check.", title="Setup",
                        severity="error" if any(f.status == "fail" for f in bad) else "warning", timeout=30)

    def action_doctor(self) -> None:
        self.run_doctor()

    @work(group="doctor", exclusive=True, exit_on_error=False)
    async def run_doctor(self) -> None:
        self.notify("Checking the setup…", timeout=5)
        findings = await doctor.run_checks(self.config, full=True)
        doctor.log_findings(findings)
        await self.push_screen_wait(ViewScreen("Doctor", doctor.render(findings)))

    # Errors: logged, and no background task may take the app down

    def record_error(self, message: str, title: str = "") -> None:
        """Keep an error for later: popups can't be copied and go away."""
        self.errors.append(f"[{datetime.now():%H:%M:%S}] {title + ': ' if title else ''}{message}")

    def errors_text(self) -> str:
        return "\n\n".join(self.errors) + "\n" if self.errors else "No errors so far.\n"

    def action_sent_reports(self) -> None:
        self.push_screen(SentReportsScreen(self.config, self.store))

    def action_show_errors(self) -> None:
        self.push_screen(ViewScreen(f"Errors this session (also in {logs.LOG_PATH})", self.errors_text()))

    def notify(self, message, *, title="", severity="information", timeout=None, markup=True, keep=True) -> None:
        if severity in ("error", "warning"):
            logs.log.warning("%s%s", f"{title}: " if title else "", message)
            if severity == "error" and keep:
                self.record_error(str(message), title)
        kwargs = {"title": title, "severity": severity, "markup": markup}
        if timeout is not None:
            kwargs["timeout"] = timeout
        super().notify(message, **kwargs)

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        if event.state == WorkerState.ERROR:
            error = event.worker.error
            logs.log.error("background task %s failed", event.worker.name,
                           exc_info=(type(error), error, error.__traceback__) if error else None)
            details = "".join(traceback.format_exception(error)).rstrip() if error else "?"
            self.record_error(f"background task {event.worker.name} failed:\n{details}", "Something went wrong")
            self.notify(f"{type(error).__name__}: {error} (E lists errors; details in {logs.LOG_PATH})",
                        title="Something went wrong", severity="error", timeout=30, keep=False)

    def table(self, name: str) -> DataTable:
        return self.query_one(f"#table-{name}", DataTable)

    # Data loading

    def source_config(self, name: str):
        return getattr(self.config, name)

    @property
    def jobs(self) -> JobBar:
        return self.query_one("#jobs", JobBar)

    def action_refresh(self) -> None:
        self.obs_password_asked = False  # a manual or periodic refresh may ask again
        enabled = [name for name in SOURCES if self.source_config(name).enabled]
        for name in SOURCES:
            self.state[name] = "refreshing…" if name in enabled else "off"
        self.refreshing = set(enabled)
        if enabled:
            self.jobs.start("refresh", "Refreshing", ", ".join(SOURCES[n][0] for n in enabled), total=len(enabled))
        for name in enabled:
            self.refresh_source(name)
        if self.gitfixes_due():
            self.check_gitfixes()
        self.update_subtitle()

    def refresh_done(self, name: str) -> None:
        self.refreshing.discard(name)
        if not self.refreshing:
            self.jobs.finish("refresh")
        else:
            total = self.jobs.jobs["refresh"].total if self.jobs.running("refresh") else None
            self.jobs.update("refresh", ", ".join(SOURCES[n][0] for n in SOURCES if n in self.refreshing),
                             done=(total or 0) - len(self.refreshing))

    @work(group="refresh", exclusive=False, exit_on_error=False)
    async def refresh_source(self, name: str) -> None:
        label, fetch = SOURCES[name]
        try:
            try:
                items = await fetch(self.source_config(name))
            except github.PartialResult as exc:  # some GitHub accounts failed: show the others
                items = exc.items
                self.notify(str(exc), title=label, severity="warning", timeout=15)
        except SourceError as exc:
            self.state[name] = "error"
            if name == "obs" and obs.NEEDS_PASSWORD in str(exc) and self.askpass:
                if not self.obs_password_asked:
                    self.obs_password_asked = True
                    self.ask_obs_password()
            else:
                self.notify(str(exc), title=label, severity="error", timeout=10)
        except Exception as exc:  # network errors, bad responses, ...
            self.state[name] = "error"
            self.notify(f"{type(exc).__name__}: {exc}", title=label, severity="error", timeout=10)
        else:
            self.items[name] = {i.key: i for i in items}
            self.known.add(name)
            self.store.save_cache(name, items)
            self.state[name] = short_time(datetime.now().astimezone().isoformat())
            self.populate_all()
            if name == "bugzilla" and self.cves_due():
                self.check_cves()
        finally:
            self.refresh_done(name)
        self.update_subtitle()

    # CVE tracking

    def assigned_cves(self) -> dict[str, dict]:
        """CVEs of the bugs currently assigned to me: {cve: {"bug": ..., "title": ...}}."""
        cves = {}
        for item in self.items["bugzilla"].values():
            if not item.extra.get("assigned", True):  # listed for a needinfo only
                continue
            # Older caches predate extra["cves"]; the summary has them too.
            for cve in item.extra.get("cves") or kernel.CVE_RE.findall(item.title):
                cves.setdefault(cve, {"bug": item.id, "title": item.title,
                                      "deadline": item.extra.get("deadline", "")})
        return cves

    def cves_due(self) -> bool:
        if not self.config.kernel.enabled or self.jobs.running("cves"):
            return False
        return self.cves_checked is None or (datetime.now() - self.cves_checked).total_seconds() > CVE_RECHECK_SECONDS

    def action_check_cves(self) -> None:
        if not self.config.kernel.enabled:
            self.notify(f"Set repo (and user) under [kernel] in {self.config.path}", title="CVE tracking is off",
                        severity="warning")
        elif not self.items["bugzilla"] and not self.store.cves():
            self.notify("CVEs come from the bugs assigned to you; Bugzilla has none (yet).", severity="warning")
        elif self.jobs.running("cves"):
            self.notify("A CVE check is already running; its progress is shown at the bottom.")
        else:
            self.check_cves(force=True)

    @work(group="cves", exclusive=True, exit_on_error=False)
    async def check_cves(self, force: bool = False) -> None:
        self.cves_checked = datetime.now()
        if "bugzilla" in self.known:  # without Bugzilla data, ownership stays as it was
            self.store.set_cve_assignment(self.assigned_cves())
        # Every CVE that was ever mine: ones I handed back may need me again.
        cves = {row["cve"]: {"bug": row["bug"], "title": row["title"]} for row in self.store.cves()}
        mine = sum(row["mine"] for row in self.store.cves())
        self.jobs.start("cves", "CVE check", f"{mine} mine, {len(cves) - mine} watched")
        self.populate_cves(self.store.annotations())  # the tab shows the spinner

        def progress(text: str, done: int, total: int) -> None:
            self.state["cves"] = text
            self.jobs.update("cves", text, done, total)
            self.update_subtitle()

        def changed(busy: set[str]) -> None:  # each row as soon as it's done
            self.show_busy_rows("cves", {f"cves:{cve}" for cve in busy})

        try:
            async with self.kernel_lock:
                errors = await kernel.update(self.config.kernel, self.store, cves, force, progress, changed=changed)
        except Exception as exc:  # git missing, repo gone, ...
            errors = [f"{type(exc).__name__}: {exc}"]
        finally:
            self.jobs.finish("cves")
            self.show_busy_rows("cves", set())
        self.cve_problems = errors
        done = short_time(datetime.now().astimezone().isoformat())
        self.state["cves"] = f"{done}, {len(errors)} problem{'s' if len(errors) > 1 else ''}" if errors else done
        # Toasts are easy to miss; the full list stays on the CVEs tab.
        for error in errors[:2]:
            self.notify(error, title="CVE check", severity="error", timeout=30)
        if len(errors) > 2:
            self.notify(f"{len(errors) - 2} more problems; see the CVEs tab", title="CVE check",
                        severity="error", timeout=30)
        self.populate_all()
        self.update_subtitle()

    @work(group="cve-states", exclusive=True, exit_on_error=False)
    async def update_cve_states(self) -> None:
        """The CVEs' branch states from the refs as they are (after a backport: "local"); no fetch, no
        check-kernel-fix."""
        if not self.config.kernel.enabled or not self.store.cves():
            return
        cves = {row["cve"]: {"bug": row["bug"], "title": row["title"]} for row in self.store.cves()}
        try:
            async with self.kernel_lock:  # after a running CVE check
                errors = await kernel.update(self.config.kernel, self.store, cves, branches_only=True)
        except Exception as exc:
            errors = [f"{type(exc).__name__}: {exc}"]
        for error in errors[:2]:
            self.notify(error, title="CVE states", severity="error", timeout=20)
        self.populate_all()

    def action_mark_handled(self) -> None:
        item = self.selected()
        if not isinstance(item, Item) or item.source != "cves":
            self.notify("Select a CVE on the CVEs tab first.", severity="warning")
        elif item.extra["owner"]:
            self.notify(f"{item.id} isn't assigned to you ({item.extra['owner']}); there's nothing to hand back.",
                        severity="warning")
        elif not item.extra["bug"]:
            self.notify(f"{item.id} has no bug to hand back.", severity="warning")
        elif self.jobs.running("cves"):
            self.notify("A CVE check is running; try again when it's done.", severity="warning")
        else:
            self.mark_handled(item.id)

    @work(group="cves", exclusive=True, exit_on_error=False)
    async def mark_handled(self, cve: str) -> None:
        """b2tf's "Mark as handled": only when every branch is pushed or merged, checked again first."""
        row = self.store.cve(cve) or {}
        bug = row.get("bug", "")
        self.jobs.start("cves", "Mark as handled", f"checking {cve} again first…")

        def progress(text: str, done: int, total: int) -> None:
            self.jobs.update("cves", f"{cve}: {text}", done, total)

        try:
            async with self.kernel_lock:
                errors = await kernel.update(self.config.kernel, self.store,
                                             {cve: {"bug": bug, "title": row.get("title", "")}}, True, progress)
        except Exception as exc:
            errors = [f"{type(exc).__name__}: {exc}"]
        finally:
            self.jobs.finish("cves")
        self.populate_cves(self.store.annotations())
        self.update_detail()
        if errors:
            self.notify("Couldn't check it again, so it isn't handed back:\n" + "\n".join(errors),
                        title=cve, severity="error", timeout=30)
            return
        branches = self.store.cve_branches(cve)
        if missing := kernel.not_handled(branches):
            self.notify("Not handled yet; every branch must be pushed or merged first:\n" + "\n".join(missing),
                        title=cve, severity="warning", timeout=20)
            return
        listing = "\n".join(f"  {b['branch']}: {b['state']}" for b in branches)
        sure = await self.push_screen_wait(ConfirmScreen(
            f"Mark {cve} as handled?\n\n{listing}\n\nBug {bug} will be reassigned to {kernel.SENTINEL} "
            "with a private comment \"All branches handled\" (scripts/python/modify-bugs --resolved-cve)."))
        if not sure:
            return
        self.jobs.start("cves", "Mark as handled", f"updating bug {bug}…")
        try:
            await kernel.hand_back(self.config.kernel, bug)
        except SourceError as exc:
            self.notify(str(exc), title=cve, severity="error", timeout=30)
            return
        finally:
            self.jobs.finish("cves")
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.store.save_cve(cve, mine=0, handled_at=stamp, released_at=stamp)
        logs.log.info("marked %s (bug %s) as handled", cve, bug)
        self.notify(f"Bug {bug} handed back to the security team. {cve} stays on the list, watched in case "
                    "a branch needs it again.", title=cve)
        self.populate_cves(self.store.annotations())
        self.update_detail()
        self.refreshing.add("bugzilla")
        self.refresh_source("bugzilla")

    def cve_problem_text(self) -> Text | None:
        if not self.cve_problems:
            return None
        text = Text(f"Last CVE check ({self.state.get('cves', '')}):\n", style="bold red")
        for problem in self.cve_problems:
            text.append(f"• {problem}\n", style="red")
        text.append("\n")
        return text

    # Git-fixes: upstream fixes for patches I backported

    def gitfixes_due(self) -> bool:
        if gitfixes.unavailable(self.config.kernel) or self.jobs.running("gitfixes"):
            return False
        tried = self.gitfixes_checked  # a check that failed isn't repeated at every refresh
        recent = tried is not None and (datetime.now() - tried).total_seconds() < CVE_RECHECK_SECONDS
        return not recent and gitfixes.due(self.config.kernel, self.store)

    def action_check_gitfixes(self) -> None:
        if problem := gitfixes.unavailable(self.config.kernel):
            self.notify(problem, title="Git-fixes", severity="warning")
        elif self.jobs.running("gitfixes"):
            self.notify("A git-fixes check is already running; its progress is shown at the bottom.")
        else:
            self.check_gitfixes()

    @work(group="gitfixes", exclusive=True, exit_on_error=False)
    async def check_gitfixes(self) -> None:
        self.gitfixes_checked = datetime.now()
        waiting = "waiting for the CVE check…" if self.kernel_lock.locked() else "starting…"
        self.jobs.start("gitfixes", "Git-fixes", waiting)
        self.show_gitfix_check(waiting)
        self.populate_gitfixes(self.store.annotations())  # the tab title shows the spinner
        self.update_detail()

        def progress(text: str, done: int, total: int) -> None:
            self.jobs.update("gitfixes", text, done, total)
            self.show_gitfix_check(text)

        def changed(busy: set[str]) -> None:  # each row as soon as it's done
            self.show_busy_rows("gitfixes", {f"gitfixes:{sha[:12]}" for sha in busy})

        try:
            async with self.kernel_lock:
                self.gitfix_problems = await gitfixes.check(self.config.kernel, self.store, progress, changed=changed)
        except Exception as exc:  # git missing, repo gone, ...
            self.gitfix_problems = [f"{type(exc).__name__}: {exc}"]
        finally:
            self.jobs.finish("gitfixes")
            self.show_busy_rows("gitfixes", set())
            self.show_gitfix_check("")
        for problem in self.gitfix_problems[:3]:
            self.notify(problem, title="Git-fixes", severity="error", timeout=30, markup=False)
        self.update_gitfix_states()

    def show_gitfix_check(self, text: str) -> None:
        """The line above the list while a check runs; "" hides it."""
        status = self.query_one("#gitfix-status", Static)
        self.gitfix_check_text = text
        status.update(f"{spinner_frame()} Checking for git-fixes: {text}")
        status.display = bool(text)

    # Spinners: the tabs of sources being refreshed or checked, and the git-fixes line

    def set_tab_label(self, name: str, label: str) -> None:
        """A tab's label; while its job runs, ``spin`` adds a spinner to it."""
        self.tab_labels[name] = label
        self.query_one(TabbedContent).get_tab(name).label = self.tab_label(name)

    def busy_tabs(self) -> set[str]:
        busy = set(self.refreshing)
        busy |= {name for name in ("cves", "gitfixes") if self.jobs.running(name)}
        return busy

    def tab_label(self, name: str, busy: set[str] | None = None) -> str:
        label = self.tab_labels.get(name, "")
        if name not in (self.busy_tabs() if busy is None else busy) or label.endswith("(off)"):
            return label
        frame = spinner_frame()
        return f"{label[:-1]}, {frame})" if label.endswith(")") else f"{label} {frame}"

    def spin(self) -> None:
        try:
            busy = self.busy_tabs()
            tabs = self.query_one(TabbedContent)
            for name in busy | self.spinning:  # the ones that just stopped get their plain label back
                if name in self.tab_labels:
                    relabel(tabs.get_tab(name), self.tab_label(name, busy))
            if self.gitfix_check_text:
                self.query_one("#gitfix-status", Static).update(
                    f"{spinner_frame()} Checking for git-fixes: {self.gitfix_check_text}")
            for name, keys in self.busy_rows.items():
                table = self.table(name)
                for key in keys:
                    if key in self.busy_marks and key in table.rows:
                        table.update_cell(key, table.ordered_columns[0].key, self.busy_cell(key, ""))
        except NoMatches:  # starting up or closing: no tabs to turn
            return
        self.spinning = busy

    def show_busy_rows(self, name: str, keys: set[str]) -> None:
        """A check stored rows or moved on: the list again, with a spinner on the rows in ``keys``."""
        self.busy_rows[name] = keys
        try:
            if name == "cves":
                self.populate_cves(self.store.annotations())
            else:
                self.populate_gitfixes(self.store.annotations())
            self.update_detail()
        except NoMatches:  # closing while a check runs
            pass

    def busy_cell(self, key: str, marks: Text | str) -> Text:
        """A row's first cell: a spinner while a check works on it, then its marks."""
        if marks:
            self.busy_marks[key] = Text(marks) if isinstance(marks, str) else marks
        marks = self.busy_marks.get(key, Text())
        busy = any(key in keys for keys in self.busy_rows.values())
        return Text(spinner_frame() if busy else " ", style="bold cyan") + marks

    @work(group="gitfix-states", exclusive=True, exit_on_error=False)
    async def update_gitfix_states(self) -> None:
        """Which listed fixes are in my work branch, for-next or merged by now (reads git, no fetch)."""
        if not gitfixes.unavailable(self.config.kernel):
            try:
                self.gitfix_states = await gitfixes.branch_states(self.config.kernel, self.store)
            except SourceError as exc:
                self.notify(str(exc), title="Git-fixes", severity="error", markup=False)
        self.populate_all()

    def populate_gitfixes(self, annotations) -> None:
        cfg = self.config.kernel
        items = gitfixes.combine(cfg, self.store, self.gitfix_states)
        self.gitfix_items = {i.key: i for i in items}
        self.gitfix_selected &= set(self.gitfix_items)
        query = self.query_one("#gitfix-filter", FilterInput).value
        found = [i for i in items if gitfixes.matches(i, query)]
        self.show_categories(items, found)
        shown = [i for i in found if self.gitfix_category in ("", gitfixes.category(i))]
        rows = []
        for item in shown:
            branches = Text("  ").join(Text(f"{b} {s}", style=gitfixes.STATE_STYLES[s])
                                       for b, s in item.extra["branches"].items())
            # One word when the branches agree; the details have each.
            applies = Text(" ").join(Text(r or "?", style=gitfixes.APPLIES_STYLES[r])
                                     for r in dict.fromkeys(item.extra["apply"].values()))
            marks = Text("●" if item.key in self.gitfix_selected else " ", style="bold green")
            rows.append((self.busy_cell(item.key, marks + self.markers(item.key, annotations=annotations)), item.id,
                         Text(item.extra["category"]), "yes" if item.extra["stable"] else "", applies, branches,
                         Text(f"{item.extra['cve']} ".lstrip(), style="bold red") + Text(truncate(item.title)),
                         short_time(item.updated)))
        self.fill(self.table("gitfixes"), rows, [i.key for i in shown])
        needed = sum(i.status == "needed" and not i.extra["hidden"] for i in items)
        chosen = f", {len(self.gitfix_selected)} selected" if self.gitfix_selected else ""
        label = "off" if gitfixes.unavailable(cfg) else f"{needed}{chosen}"
        self.set_tab_label("gitfixes", f"Git-fixes ({label})")

    def show_categories(self, items: list[Item], found: list[Item]) -> None:
        """The line above the list: every category with its number of fixes matching the filter, biggest first."""
        total = Counter(gitfixes.category(i) for i in items)
        counts = Counter(gitfixes.category(i) for i in found)
        if self.gitfix_category not in total:
            self.gitfix_category = ""
        # Ordered by the unfiltered size, so they stay in place while a filter is typed.
        self.gitfix_categories = ["", *sorted(total, key=lambda c: (-total[c], c))]
        line = Content("  ").join(
            Content.from_markup(f"[@click=app.show_category({i})]$name[/]", name=f" {c or 'All'} "
                                f"{counts[c] if c else len(found)} ")
            .stylize("reverse bold" if c == self.gitfix_category else "")
            for i, c in enumerate(self.gitfix_categories))
        self.query_one("#gitfix-categories", Static).update(line)

    def action_show_category(self, index: int) -> None:
        self.gitfix_category = self.gitfix_categories[index % len(self.gitfix_categories)]
        self.populate_gitfixes(self.store.annotations())
        self.update_detail()

    def action_next_category(self, step: int) -> None:
        self.action_show_category(self.gitfix_categories.index(self.gitfix_category) + step)

    def gitfix_summary(self) -> Item | None:
        """The Overview's one line for the whole list."""
        needed = [i for i in self.gitfix_items.values() if i.status == "needed" and not i.extra["hidden"]]
        if not needed:
            return None
        per_branch = {b: sum(i.extra["branches"].get(b) == "needed" for i in needed)
                      for b in self.config.kernel.gitfix_branches}
        stable = sum(i.extra["stable"] for i in needed)
        title = ", ".join(f"{b}: {n}" for b, n in per_branch.items() if n)
        return Item("gitfixes", "summary", f"Upstream fixes for my backports ({title}; {stable} tagged for stable)",
                    status=f"{len(needed)} needed", detail="Press 8 for the list.")

    def selected_fixes(self) -> list[Item]:
        """The marked fixes, or the one under the cursor."""
        if self.gitfix_selected:
            return [self.gitfix_items[key] for key in self.gitfix_selected]
        item = self.selected()
        return [item] if isinstance(item, Item) and item.kind == "gitfix" else []

    def action_view_commit(self) -> None:
        item = self.selected()
        if not isinstance(item, Item):
            return
        if item.kind == "gitfix":
            self.view_commit(item, [item.extra["sha"]])
        elif item.kind == "cve":
            if item.extra["commits"]:
                self.view_commit(item, item.extra["commits"])
            else:
                self.notify(f"No upstream commit known for {item.id} (check-kernel-fix hasn't named one).",
                            severity="warning")
        elif item.source == "git":
            path = Path(item.extra["path"])
            self.view_commit(item, [], localgit.show(path), remake=lambda context: localgit.show(path, context))
        elif item.source == "github":
            repo, _, number = item.id.partition("#")
            if number.isdigit() and item.extra.get("accounts"):
                self.view_commit(item, [], github.show(item.extra["accounts"][0], repo, int(number)))
            elif item.url:  # a release, CI run, ...: nothing to show here
                self.open_url(item.url)

    @work(group="view-commit", exclusive=True, exit_on_error=False)
    async def view_commit(self, item: Item, shas: list[str], text=None, remake=None) -> None:
        """Upstream commits, or ``text`` (an awaitable), in the viewer (with an AI review on a)."""
        try:
            text = await text if text is not None else await kernel.show(self.config.kernel, *shas)
        except SourceError as exc:
            self.notify(str(exc), title=f"Can't show {item.id}", severity="error")
            return
        title = item.id if item.source == "git" else item.title if item.id in item.title else f"{item.id}: {item.title}"
        if item.source == "git":
            subject = Subject("git", title, text)
        elif item.source == "github":
            subject = Subject("pr" if text.startswith("Pull request") else "issue", title, text,
                              [line for line in item.detail.splitlines() if line.strip()])
        else:  # an upstream kernel commit: the AI may look at the code around it
            linux = self.config.kernel.linux_path
            background = [line for line in item.detail.splitlines() if line.strip()][:60]
            subject = Subject("kernel", title, text, background, sha=shas[0] if shas else "",
                              linux=linux if linux.name and (linux / ".git").exists() else None)
        if remake is None and item.source != "github":
            remake = lambda context: kernel.show(self.config.kernel, *shas, context=context)  # noqa: E731
        self.push_screen(ViewerScreen(title, subject, self.config.ollama, item.url, remake,
                                      no_context="GitHub serves pull request diffs with 3 lines of context."))

    def action_select_fix(self) -> None:
        table = self.table("gitfixes")
        if key := self.row_key(table):
            self.gitfix_selected ^= {key}
            self.populate_gitfixes(self.store.annotations())
            table.action_cursor_down()

    def action_hide_fix(self) -> None:
        for item in self.selected_fixes():
            self.store.hide_gitfix(item.extra["sha"], list(item.extra["branches"]), item.title,
                                   hide=not item.extra["hidden"])
        self.gitfix_selected.clear()
        self.populate_all()

    def action_filter_fixes(self) -> None:
        self.query_one("#gitfix-filter", FilterInput).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "gitfix-filter":
            self.populate_gitfixes(self.store.annotations())
            self.update_detail()

    def update_subtitle(self) -> None:
        parts = [f"{label} {self.state.get(name, '')}".strip() for name, (label, _) in SOURCES.items()]
        if self.config.kernel.enabled:
            parts.append(f"CVEs {self.state.get('cves', '')}".strip())
        self.sub_title = " · ".join(parts)

    # Table population

    def markers(self, key: str, attention: bool = False, annotations=None) -> Text:
        pinned, note = (annotations or {}).get(key, (False, ""))
        text = Text()
        text.append("★" if pinned else " ", style="yellow")
        text.append("!" if attention else " ", style="bold red")
        text.append("✎" if note.strip() else " ", style="cyan")
        return text

    def item_row(self, item: Item, annotations) -> tuple:
        title = Text(truncate(item.title), style="bold" if item.attention else "")
        status = Text(item.status, style="red" if item.attention else "")
        return self.markers(item.key, item.attention, annotations), item.id, item.priority, status, title, short_time(item.updated)

    def populate_all(self) -> None:
        annotations = self.store.annotations()
        for name in SOURCES:
            rows = [self.item_row(i, annotations) for i in self.items[name].values()]
            self.fill(self.table(name), rows, list(self.items[name]))
            label = SOURCES[name][0]
            attention = sum(i.attention for i in self.items[name].values())
            if not self.source_config(name).enabled:
                self.set_tab_label(name, f"{label} (off)")
            else:
                self.set_tab_label(name, f"{label} ({len(rows)}{f', {attention}!' if attention else ''})")

        self.populate_cves(annotations)
        self.populate_gitfixes(annotations)

        topics = self.store.topics()
        status_style = {"active": "bold green", "open": "", "done": "dim"}
        self.fill(
            self.table("topics"),
            [
                (
                    self.markers(t.key, annotations=annotations),
                    str(t.id),
                    Text(t.status, style=status_style.get(t.status, "")),
                    Text(truncate(t.title), style="dim" if t.status == "done" else ""),
                    short_time(t.updated),
                )
                for t in topics
            ],
            [t.key for t in topics],
        )
        open_topics = sum(t.status != "done" for t in topics)
        self.query_one(TabbedContent).get_tab("topics").label = f"Topics ({open_topics})"

        self.populate_journal()
        self.populate_overview(annotations, topics)
        self.update_detail()

    def populate_cves(self, annotations) -> None:
        items = kernel.cve_items(self.store, self.config.bugzilla.web_url)
        self.cve_items = {i.key: i for i in items}
        rows = []
        for item in items:
            branches = Text()
            for i, (branch, state) in enumerate(item.extra["branches"]):
                if i:
                    branches.append("  ")
                branches.append(f"{branch} {state}", style=kernel.STATE_STYLES.get(state, ""))
                if applies := item.extra["applies"].get(branch):
                    branches.append(f" ({applies})", style=kernel.APPLIES_STYLES[applies])
            if not item.extra["branches"]:
                branches.append(item.status, style="dim")
            owner = item.extra["owner"]
            title = Text()
            if owner:
                title.append(f"[{owner}] ", style="dim italic")
            title.append(truncate(item.title.split(": ", 2)[-1], 60),
                         style="bold" if item.attention else "dim" if owner else "")
            deadline = item.extra["deadline"]
            rows.append((self.busy_cell(item.key, self.markers(item.key, item.attention, annotations)),
                         Text(item.id, style="dim" if owner and not item.attention else ""),
                         item.extra["bug"], item.priority,
                         Text(deadline["text"], style=kernel.DEADLINE_STYLES[deadline["state"]]), branches, title))
        self.fill(self.table("cves"), rows, list(self.cve_items))
        attention = sum(i.attention for i in items)
        if not self.config.kernel.enabled:
            self.set_tab_label("cves", "CVEs (off)")
        else:
            mine = sum(not i.extra["owner"] for i in items)
            watched = f" +{len(items) - mine} watched" if len(items) > mine else ""
            self.set_tab_label("cves", f"CVEs ({mine}{watched}{f', {attention}!' if attention else ''})")

    def populate_journal(self) -> None:
        """Recent journal entries: enough to review a multi-week report."""
        today = datetime.now().date()
        this_week = report.week_start(today)
        entries = self.store.journal(report.utc_iso(report.week_start(today - timedelta(weeks=JOURNAL_WEEKS - 1))))
        self.fill(
            self.table("journal"),
            [
                (
                    datetime.fromisoformat(e.ts).astimezone().strftime("%a %Y-%m-%d %H:%M"),
                    Text(e.rating, style=RATING_STYLES.get(e.rating, "")),
                    truncate(e.item_ref or e.item_title, 30),
                    truncate(e.text),
                )
                for e in entries
            ],
            [e.key for e in entries],
        )
        current = sum(e.ts >= report.utc_iso(this_week) for e in entries)
        self.query_one(TabbedContent).get_tab("journal").label = f"Journal ({current})"

    def populate_overview(self, annotations, topics: list[Topic]) -> None:
        """Everything that needs me now: pinned things, things needing attention, active topics."""
        entries = []  # (rank, days until the deadline, key, row)
        no_deadline = {"text": "", "state": "none", "days": None}

        def cell(deadline: dict) -> Text:
            return Text(deadline["text"], style=kernel.DEADLINE_STYLES[deadline["state"]])

        for name, (label, _) in SOURCES.items():
            for item in self.items[name].values():
                pinned = annotations.get(item.key, (False, ""))[0]
                if pinned or item.attention:
                    rank = 0 if item.attention else 1
                    deadline = kernel.deadline_info(item.extra.get("deadline", ""), False)
                    entries.append((rank, deadline["days"], item.key, (
                        self.markers(item.key, item.attention, annotations),
                        label, item.id, Text(item.status, style="red" if item.attention else ""),
                        cell(deadline), truncate(item.title), short_time(item.updated),
                    )))
        for item in self.cve_items.values():
            pinned = annotations.get(item.key, (False, ""))[0]
            if pinned or item.attention:
                deadline = item.extra["deadline"]
                entries.append((0 if item.attention else 1, deadline["days"], item.key, (
                    self.markers(item.key, item.attention, annotations),
                    "CVE", item.id, Text(item.status, style=kernel.STATE_STYLES.get(item.status, "")),
                    cell(deadline), truncate(item.title), short_time(item.updated),
                )))
        for topic in topics:
            pinned = annotations.get(topic.key, (False, ""))[0]
            if topic.status == "active" or (pinned and topic.status != "done"):
                entries.append((1, None, topic.key, (
                    self.markers(topic.key, annotations=annotations),
                    "Topic", str(topic.id), Text(topic.status, style="bold green"),
                    cell(no_deadline), truncate(topic.title), short_time(topic.updated),
                )))
        fixes = [i for i in self.gitfix_items.values() if annotations.get(i.key, (False, ""))[0]]
        if summary := self.gitfix_summary():
            fixes.append(summary)
        for item in fixes:
            entries.append((1, None, item.key, (
                self.markers(item.key, annotations=annotations), "Git-fixes",
                "" if item.id == "summary" else item.id, item.status, cell(no_deadline),
                Text(truncate(item.title)), short_time(item.updated),
            )))
        # Needs attention first, then pinned/active; soonest deadline first within each.
        entries.sort(key=lambda e: (e[0], e[1] is None, e[1] or 0))
        entries = [(rank, key, row) for rank, _, key, row in entries]
        self.fill(self.table("overview"), [e[2] for e in entries], [e[1] for e in entries])
        self.query_one(TabbedContent).get_tab("overview").label = f"Overview ({len(entries)})"

    def fill(self, table: DataTable, rows: list[tuple], keys: list[str]) -> None:
        """Replace a table's rows, keeping the cursor on the same item where possible."""
        current = self.row_key(table)
        table.clear()
        for key, row in zip(keys, rows):
            table.add_row(*row, key=key)
        if current in keys:
            table.move_cursor(row=keys.index(current), animate=False)

    # Selection helpers

    def active_table(self) -> DataTable:
        return self.table(self.query_one(TabbedContent).active or "overview")

    @staticmethod
    def row_key(table: DataTable) -> str | None:
        if table.row_count == 0:
            return None
        try:
            return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        except Exception:
            return None

    def selected(self) -> Item | Topic | JournalEntry | None:
        key = self.row_key(self.active_table())
        if key is None:
            return None
        source, _, ident = key.partition(":")
        if source == "topic":
            return self.store.topic(int(ident))
        if source == "journal":
            return self.store.journal_entry(int(ident))
        if source == "cves":
            return self.cve_items.get(key)
        if source == "gitfixes":
            return self.gitfix_summary() if ident == "summary" else self.gitfix_items.get(key)
        return self.items.get(source, {}).get(key)

    # Detail pane

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table is self.active_table():
            self.update_detail()

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        self.active_table().focus()
        self.update_detail()
        self.refresh_bindings()  # keys that belong to one tab (h on CVEs)

    def update_detail(self) -> None:
        widget = self.query_one("#detail-text", Static)
        selected = self.selected()
        tab = self.query_one(TabbedContent).active
        if selected is None:
            if tab in SOURCES and not self.source_config(tab).enabled:
                text = Text(f"{SOURCES[tab][0]} is not configured.\n", style="bold")
                text.append(f"{DISABLED_HINTS[tab]}\nConfig file: {self.config.path}")
                widget.update(text)
            elif tab == "cves" and not self.config.kernel.enabled:
                kern = self.config.kernel
                text = Text("CVE tracking is not configured.\n", style="bold")
                if not (kern.path / ".git").exists():
                    text.append(f"Press S and set the kernel-source checkout ({kern.path} isn't one).")
                else:
                    text.append("Press S and set your user (users/<user>/<branch>/for-next); the repo's git "
                                "user.email didn't give one.")
                text.append(f"\nConfig file: {self.config.path}")
                widget.update(text)
            elif tab == "cves":
                text = self.cve_problem_text() or Text()
                text.append("No CVEs tracked yet. They come from the open bugs assigned to you; press c to "
                            "check now (fetches kernel-source first).")
                widget.update(text)
            elif tab == "gitfixes":
                problems = "\n".join(self.gitfix_problems)
                hint = gitfixes.unavailable(self.config.kernel) or problems or (
                    "No fixes match the filter." if self.gitfix_items else
                    "Checking; the list appears when it's done." if self.jobs.running("gitfixes") else
                    "No missing fixes known for your backports. Press c to check now.")
                widget.update(Text(hint))
            elif tab == "topics":
                widget.update("No topics yet. Press [b]n[/b] to create one.")
            elif tab == "journal":
                widget.update(
                    f"Nothing logged in the last {JOURNAL_WEEKS} weeks. Press [b]j[/b] on any row to log "
                    "work on it, or here for work not tied to an item.\n[b]w[/b] opens last week's report, "
                    "[b]W[/b] asks which weeks to cover."
                )
            elif tab == "overview":
                widget.update("Nothing pinned or needing attention. Press [b]p[/b] on any row to pin it here.")
            else:
                widget.update("Nothing here.")
            return

        # Remote text is full of brackets ("[ECO] ..."), so build Text objects
        # instead of markup strings.
        if isinstance(selected, JournalEntry):
            text = Text(f"[{selected.rating}] ", style=RATING_STYLES.get(selected.rating, ""))
            ts = datetime.fromisoformat(selected.ts).astimezone()
            text.append(f"{ts:%A %Y-%m-%d %H:%M}\n", style="bold")
            if selected.item_key:
                text.append(f"On: {' - '.join(p for p in (selected.item_ref, selected.item_title) if p)}\n")
            text.append(f"\n{selected.text}")
            widget.update(text)
            return

        pinned, note = self.store.annotation(selected.key)
        text = Text("★ " if pinned else "", style="yellow")
        if isinstance(selected, Topic):
            text.append(f"Topic #{selected.id}: {selected.title}\n", style="bold")
            text.append(
                f"Status: {selected.status}   Created: {short_time(selected.created)}   "
                f"Updated: {short_time(selected.updated)}\n\n{selected.notes}"
            )
        else:
            meta = "   ".join(
                part for part in (
                    f"Status: {selected.status}" if selected.status else "",
                    f"{'CVSS' if selected.kind == 'cve' else 'Priority'}: {selected.priority}" if selected.priority else "",
                    f"Updated: {short_time(selected.updated)}" if selected.updated else "",
                ) if part
            )
            text.append(f"{selected.id}: {selected.title}\n", style="bold")
            text.append(f"{meta}\n")
            text.append(selected.url, style=f"underline link {selected.url}" if selected.url else "")
            text.append(f"\n{selected.detail}")
            if note.strip():
                text.append("\n\n✎ Note:\n", style="cyan")
                text.append(note)
        if isinstance(selected, Item) and selected.source == "github" and selected.extra.get("repo"):
            repo = selected.extra["repo"]
            if github.in_report(self.config.github, repo):
                text.append(f"\n\nWork report: {repo} is included.", style="green")
            else:
                text.append(f"\n\nWork report: {repo} is left out (R adds it).", style="dim")
        if tab == "cves" and (problems := self.cve_problem_text()):
            text = problems + text
        widget.update(text)

    # Actions

    def action_tab(self, tab: str) -> None:
        self.query_one(TabbedContent).active = tab

    def action_open(self) -> None:
        selected = self.selected()
        if isinstance(selected, Item) and selected.url:
            self.open_url(selected.url)

    def action_yank(self) -> None:
        selected = self.selected()
        if isinstance(selected, Item) and selected.url:
            self.copy_to_clipboard(selected.url)
            self.notify(f"Copied {selected.url}")

    def action_pin(self) -> None:
        selected = self.selected()
        if not isinstance(selected, (Item, Topic)):
            return
        pinned, _ = self.store.annotation(selected.key)
        self.store.set_pinned(selected.key, not pinned)
        self.populate_all()

    def action_edit(self) -> None:
        selected = self.selected()
        if isinstance(selected, Topic):
            self.edit_topic(selected)
        elif isinstance(selected, JournalEntry):

            def update(result: tuple[str, str] | None) -> None:
                if result is not None:
                    self.store.update_journal(selected.id, *result)
                    self.populate_all()

            self.push_screen(JournalScreen("Edit journal entry", selected), update)
        elif isinstance(selected, Item):
            _, note = self.store.annotation(selected.key)

            def save(result: str | None) -> None:
                if result is not None:
                    self.store.set_note(selected.key, result)
                    self.populate_all()

            self.push_screen(NoteScreen(selected.id, note), save)

    def action_new_topic(self) -> None:
        self.edit_topic(None)

    def edit_topic(self, topic: Topic | None) -> None:
        def save(result: tuple[str, str] | None) -> None:
            if result is None:
                return
            title, notes = result
            if topic is None:
                self.store.add_topic(title, notes)
            else:
                self.store.update_topic(topic.id, title=title, notes=notes)
            self.populate_all()

        self.push_screen(TopicScreen(topic), save)

    def action_cycle_status(self) -> None:
        selected = self.selected()
        if not isinstance(selected, Topic):
            self.notify("Status can only be changed on topics", severity="warning")
            return
        idx = TOPIC_STATUSES.index(selected.status) if selected.status in TOPIC_STATUSES else -1
        self.store.update_topic(selected.id, status=TOPIC_STATUSES[(idx + 1) % len(TOPIC_STATUSES)])
        self.populate_all()

    def action_delete(self) -> None:
        selected = self.selected()
        if isinstance(selected, Topic):
            question, delete = f"Delete topic “{selected.title}”?", self.store.delete_topic
        elif isinstance(selected, JournalEntry):
            question, delete = f"Delete journal entry “{truncate(selected.text, 40)}”?", self.store.delete_journal
        else:
            return

        def confirm(yes: bool | None) -> None:
            if yes:
                delete(selected.id)
                self.populate_all()

        self.push_screen(ConfirmScreen(question), confirm)

    def action_journal(self) -> None:
        """Log work, attached to the selected item or topic if there is one."""
        selected = self.selected()
        if isinstance(selected, (Item, Topic)):
            ref, title = report_label(selected)
            key, heading = selected.key, f"Log work on {' - '.join(p for p in (ref, title) if p)}"
        else:
            key, ref, title, heading = "", "", "", "Log work (not tied to an item)"

        def save(result: tuple[str, str] | None) -> None:
            if result is not None:
                text, rating = result
                self.store.add_journal(text, rating, key, ref, title)
                self.populate_all()
                self.notify("Logged")

        self.push_screen(JournalScreen(truncate(heading, 90)), save)

    def action_toggle_report_repo(self) -> None:
        """Add the selected row's repository to the work report's repos, or take it out."""
        item = self.selected()
        if not isinstance(item, Item) or not item.extra.get("repo"):
            return
        repo, cfg = item.extra["repo"], self.config.github
        if github.in_report(cfg, repo) and not github.listed_exactly(cfg, repo):
            self.notify(f"{repo} is in the report through a pattern in report_repos ({', '.join(cfg.report_repos)}); "
                        "change it in Settings (S), GitHub.", severity="warning")
            return
        values = settings.form_values(self.config.path)
        repos = [r for r in values["github"]["report_repos"] if r.strip().lower() != repo.lower()]
        added = len(repos) == len(values["github"]["report_repos"])
        values["github"]["report_repos"] = repos + [repo] if added else repos
        try:
            settings.save(self.config.path, values)
        except (OSError, ValueError) as exc:
            self.notify(f"Couldn't save {self.config.path}: {exc}", severity="error")
            return
        self.config = load_config(self.config.path)
        self.notify(f"{repo}: its work {'goes into' if added else 'is left out of'} the weekly report")
        self.update_detail()

    def action_report(self) -> None:
        self.open_report(report.parse_period("last"))

    def action_backport(self) -> None:
        """Backport dialog, pre-filled from check-kernel-fix when a CVE is selected."""
        if not (self.config.kernel.path / ".git").exists():
            self.notify(f"No kernel-source checkout at {self.config.kernel.path}; press S to set it",
                        severity="warning")
            return
        selected = self.selected()
        plan, fixes = None, {}
        if self.query_one(TabbedContent).active == "gitfixes":
            chosen = self.selected_fixes()
            cves = [i for i in chosen if i.extra["cve"]]
            if cves and len(chosen) > 1:  # one References value per run
                self.notify(f"Left out {', '.join(i.extra['cve'] for i in cves)}: backport it on its own, so it gets "
                            "the CVE's references.", severity="warning")
                chosen = [i for i in chosen if not i.extra["cve"]]
            elif cves:
                cve = cves[0].extra["cve"]
                plan = backport.plan_from_check(cve, (self.store.cve(cve) or {}).get("output", ""))
            fixes = gitfixes.to_backport(chosen, self.config.kernel.gitfix_branches)
            if chosen and not fixes:
                self.notify("Already backported; it's waiting to be pushed or merged.")
                return
        elif isinstance(selected, Item) and selected.kind == "cve":
            row = self.store.cve(selected.id) or {}
            plan = backport.plan_from_check(selected.id, row.get("output", ""))

        def start(request: dict | None) -> None:
            if request:
                self.push_screen(BackportScreen(self.config, request), done)

        def done(_: None) -> None:
            self.gitfix_selected.clear()
            self.update_gitfix_states()
            self.update_cve_states()

        self.push_screen(BackportDialog(plan, self.config.kernel.branch_suffix, fixes), start)

    def action_settings(self) -> None:
        def saved(changed: bool | None) -> None:
            if not changed:
                return
            self.config = load_config(self.config.path)
            self.notify(f"Saved {self.config.path}")
            self.populate_all()
            self.action_refresh()

        self.push_screen(SettingsScreen(self.config.path), saved)

    def action_report_period(self) -> None:
        self.push_screen(PeriodScreen(), lambda period: period and self.open_report(period))

    def open_report(self, period: report.Period) -> None:
        self.push_screen(ReportScreen(self.config, self.store, period), lambda _: self.populate_all())


def run_report(config: Config, store: Store, args: argparse.Namespace) -> int:
    try:
        period = report.parse_period(args.weeks)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.mail:
        return run_mail(config, store, period, args)
    if args.ai and not config.ollama.enabled:
        print(f"--ai needs a model under [ollama] in {config.path}", file=sys.stderr)
        return 2

    def progress(done: int, total: int) -> None:
        print(f"{config.ollama.model}: item {done + 1}/{total}", file=sys.stderr)

    def kernel_info(text: str) -> None:  # what the AI gets, on stderr so stdout stays the report
        print(text + "\n", file=sys.stderr)

    text, errors = asyncio.run(report.generate(config, store, period, args.ai, progress, kernel_info))
    for error in errors:
        print(f"warning: {error}", file=sys.stderr)
    if not args.save:
        print(text, end="")
        return 0
    path = report.report_path(config, period)
    if path.exists() and not args.force:
        print(f"{path} exists (it may contain your edits); use --force to overwrite", file=sys.stderr)
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    print(path)
    return 0


def run_mail(config: Config, store: Store, period: report.Period, args: argparse.Namespace) -> int:
    """Mail the saved report file (what you edited), after showing it and asking."""
    cfg = config.mail
    path = report.report_path(config, period)
    if not path.exists():
        print(f"{path} doesn't exist: save the report first (in the TUI, or dashboard report --save)",
              file=sys.stderr)
        return 1
    text = path.read_text()
    kind = args.mail if args.mail in ("test", "list") else "other"
    try:
        to = mail.target(cfg, kind, args.mail)
        msg = mail.build_message(cfg, text, to, asyncio.run(mail.sender(cfg)))
    except SourceError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(mail.preview(cfg, msg, to))
    if args.dry_run:
        try:
            print("\n=== msmtp --pretend (no connection made)\n" + asyncio.run(mail.pretend(cfg)))
        except SourceError as exc:
            print(f"msmtp --pretend failed: {exc}", file=sys.stderr)
        print(f"\nDRY RUN: nothing was sent to {to.label}.")
        return 0
    before = [s for s in store.sent(period.label) if s["kind"] == to.kind]
    if before:
        print(f"\nNote: already sent to {before[-1]['recipients']} at {before[-1]['sent_at']} (UTC).")
    if not args.yes:
        try:
            if to.kind == "list":
                answer = input(f"\nThis mails the report to {to.label}. Type send to go ahead: ").strip().lower()
                go = answer == "send"
            else:
                go = input(f"\nSend it to {to.label}? [y/N] ").strip().lower() in ("y", "yes")
        except (EOFError, KeyboardInterrupt):
            go = False
        if not go:
            print("Not sent.")
            return 1
    try:
        asyncio.run(mail.send(cfg, msg, to))
    except SourceError as exc:
        print(f"Not sent: {exc}", file=sys.stderr)
        return 1
    store.record_sent(period.label, to.kind, to.label, msg["Subject"], msg["Message-ID"], text)
    print(f"Sent to {to.label}.")
    return 0


async def cve_plan(config: Config, store: Store, cve: str) -> backport.CvePlan:
    """The CVE's per-branch commits from the cached check-kernel-fix run (running it if needed)."""
    row = store.cve(cve)
    output = row["output"] if row else ""
    if not output:
        print(f"Running check-kernel-fix {cve}…", file=sys.stderr)
        output, problem = await kernel.check_kernel_fix(config.kernel, cve)
        if problem:
            print(problem, file=sys.stderr)
    return backport.plan_from_check(cve, output)


def run_backport(config: Config, store: Store, args: argparse.Namespace) -> int:
    ui = backport.ConsoleUi(config.kernel.viewer, config.kernel.diff_viewer, config.kernel.editor)
    if not config.kernel.path.joinpath(".git").exists():
        print(f"No kernel-source checkout at {config.kernel.path}; set [kernel] repo", file=sys.stderr)
        return 2

    async def go() -> int:
        refs, commits, branch = args.refs, list(args.commits), args.branch
        if args.cve:
            plan = await cve_plan(config, store, args.cve)
            refs = refs or plan.refs
            if not branch:
                if not plan.commits:
                    ui.log(f"check-kernel-fix lists no branch that needs {args.cve}: "
                           f"{plan.check.summary or 'no result'}", "yellow")
                    return 1
                choices = [(str(i), f"{b} ({plan.check.needed.get(b, '')} {sha[:12]})")
                           for i, (b, sha) in enumerate(sorted(plan.commits.items()), 1)]
                key = await ui.ask(f"Which branch for {args.cve}?", choices + [("q", "quit")], "1")
                if key == "q":
                    return 1
                branch = sorted(plan.commits)[int(key) - 1]
            if not commits:
                if branch not in plan.commits:
                    ui.log(f"check-kernel-fix names no commit for {branch}; give the hashes", "red")
                    return 1
                commits = [plan.commits[branch]]
        if not branch or not commits:
            ui.log("Give --branch and commit hashes, or --cve", "red")
            return 2
        porter = backport.Backporter(config.kernel, branch, ui, refs or "git-fixes", args.mainline,
                                     args.yes, fetch=not args.no_fetch, ollama=config.ollama)
        try:
            outcomes = await porter.backport(commits)
            ui.log("")
            for o in outcomes:
                ui.log(f"{o.result:12} {o.sha[:12]} {o.subject}")
            for line in await porter.summary():
                ui.log(line, "bold")
        except backport.BackportError as exc:
            ui.log(str(exc), "bold red")
            return 1
        finally:
            porter.close()
        return 0 if all(o.result != "failed" for o in outcomes) else 1

    try:
        return asyncio.run(go())
    except (KeyboardInterrupt, EOFError):
        print("\nInterrupted. Check the worktree for a half-done patch.", file=sys.stderr)
        return 130


def run_clean(config: Config) -> int:
    removed, skipped = backport.clean_all_scratch(config.kernel)
    root = backport.scratch_root(config.kernel)
    print(f"Removed {len(removed)} scratch director{'y' if len(removed) == 1 else 'ies'} in {root}"
          + (f": {', '.join(removed)}" if removed else ""))
    if skipped:
        print(f"Skipped (a backport is running): {', '.join(skipped)}")
    return 0


def run_doctor(config: Config) -> int:
    findings = asyncio.run(doctor.run_checks(config, full=True))
    doctor.log_findings(findings)
    print(doctor.render(findings))
    return 1 if any(f.status == "fail" for f in findings) else 0


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="dashboard", description="Track Bugzilla bugs, Jira issues, OBS packages and personal topics."
    )
    parser.add_argument("--config", type=Path, default=CONFIG_PATH, help=f"config file (default {CONFIG_PATH})")
    parser.add_argument("--db", type=Path, default=DATA_DIR / "dashboard.db", help="local database")
    commands = parser.add_subparsers(dest="command")
    rep = commands.add_parser("report", help="generate the weekly report without the TUI")
    rep.add_argument("--weeks", "--week", dest="weeks", metavar="PERIOD", help=report.PERIOD_HELP)
    rep.add_argument("--ai", action="store_true", help="let the Ollama model write the item descriptions")
    rep.add_argument("--save", action="store_true", help="write the report .txt instead of printing it")
    rep.add_argument("--force", action="store_true", help="with --save, overwrite an existing report")
    rep.add_argument("--mail", metavar="TO", help="mail the saved report: test, list, or an address "
                     "(shows it and asks first)")
    rep.add_argument("--dry-run", action="store_true", help="with --mail: show the email, send nothing")
    rep.add_argument("--yes", action="store_true", help="with --mail: don't ask (sends to the list too!)")
    bp = commands.add_parser("backport", help="backport upstream commits to a kernel-source branch (never pushes)")
    bp.add_argument("commits", nargs="*", help="upstream commit hashes (default with --cve: from check-kernel-fix)")
    bp.add_argument("--branch", "-b", help="target branch, e.g. SL-16.0; work goes to <branch><suffix>")
    bp.add_argument("--cve", help="take the commit and References from this CVE")
    bp.add_argument("--refs", default="", help='References tag, e.g. "CVE-2026-1 bsc#2" (default: git-fixes)')
    bp.add_argument("--mainline", default="", help="Patch-mainline value when the commit isn't in a tag yet")
    bp.add_argument("--yes", "-y", action="store_true", help="commit what applies, skip what doesn't, no questions")
    bp.add_argument("--no-fetch", action="store_true", help="skip git fetch origin")
    commands.add_parser("doctor", help="check that everything the dashboard depends on works")
    commands.add_parser("clean", help="free the backport scratch directory (expanded kernel trees)")
    args = parser.parse_args()

    logs.setup()
    config = load_config(args.config)
    for problem in config.problems:
        logs.log.warning("config: %s", problem)
        if args.command:
            print(f"config problem: {problem}", file=sys.stderr)
    store = Store(args.db)
    try:
        if args.command == "report":
            sys.exit(run_report(config, store, args))
        if args.command == "backport":
            sys.exit(run_backport(config, store, args))
        if args.command == "doctor":
            sys.exit(run_doctor(config))
        if args.command == "clean":
            sys.exit(run_clean(config))
        lock_path = args.db.parent / "dashboard.lock"
        lock = locks.try_lock(lock_path)
        app = Dashboard(config, store, other_instance="" if lock is not None else locks.holder(lock_path) or "?",
                        prompts=True)
        try:
            app.run()
        finally:
            locks.release(lock)
            if app.errors:  # back in the terminal: the errors stay readable (and copyable) there
                print(f"Errors during this session (also in {logs.LOG_PATH}):\n", file=sys.stderr)
                print(app.errors_text(), file=sys.stderr)
    except Exception:
        logs.log.exception("the dashboard crashed")
        raise
    finally:
        store.close()


if __name__ == "__main__":
    main()

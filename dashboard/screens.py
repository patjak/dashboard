"""Screens and dialogs: topics, notes, journal entries, the report editor and settings."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from pathlib import Path

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    Button, DataTable, DirectoryTree, Footer, Input, Label, OptionList, RadioButton, RadioSet, RichLog, SelectionList, Static, Switch,
    TabbedContent, TabPane, TextArea,
)
from textual.widgets.selection_list import Selection
from textual.widgets.option_list import Option

from dashboard import backport, logs, mail, report, settings
from dashboard.config import Config
from dashboard.models import RATINGS, JournalEntry, Topic
from dashboard.sources import SourceError
from dashboard.store import Store
from dashboard.widgets import SPIN_INTERVAL, spinner_frame

DIALOG_CSS = """
ModalScreen {
    align: center middle;
}
.dialog OptionList, .dialog OptionList:focus {
    height: auto;
    max-height: 20;
    margin-top: 1;
    border: none;
    padding: 0;
}
.dialog .hint {
    color: $text-muted;
    margin-top: 1;
}
.dialog {
    width: 80%;
    max-width: 100;
    height: auto;
    max-height: 90%;
    border: thick $accent;
    background: $surface;
    padding: 1 2;
}
.dialog TextArea {
    height: 12;
}
.dialog .buttons {
    height: auto;
    align-horizontal: right;
    margin-top: 1;
}
.dialog Button {
    margin-left: 2;
}
"""


class TopicScreen(ModalScreen[tuple[str, str] | None]):
    """Create or edit a topic. Dismisses with (title, notes) or None."""

    SCOPED_CSS = False  # so the centring rule applies to the screen itself
    DEFAULT_CSS = DIALOG_CSS
    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("ctrl+s", "save", "Save"),
    ]

    def __init__(self, topic: Topic | None = None):
        super().__init__()
        self.topic = topic

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label("Edit topic" if self.topic else "New topic")
            yield Input(self.topic.title if self.topic else "", placeholder="Title", id="title")
            yield Label("Notes (markdown, ctrl+s to save)")
            yield TextArea(self.topic.notes if self.topic else "", id="notes", language="markdown")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Save", variant="primary", id="save")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save":
            self.action_save()
        else:
            self.action_cancel()

    def on_input_submitted(self) -> None:
        self.query_one("#notes", TextArea).focus()

    def action_save(self) -> None:
        title = self.query_one("#title", Input).value.strip()
        if not title:
            self.notify("A topic needs a title", severity="warning")
            return
        self.dismiss((title, self.query_one("#notes", TextArea).text))

    def action_cancel(self) -> None:
        self.dismiss(None)


class NoteScreen(ModalScreen[str | None]):
    """Edit the local note attached to a remote item."""

    SCOPED_CSS = False  # so the centring rule applies to the screen itself
    DEFAULT_CSS = DIALOG_CSS
    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("ctrl+s", "save", "Save"),
    ]

    def __init__(self, heading: str, note: str):
        super().__init__()
        self.heading = heading
        self.note = note

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(f"Note for {self.heading} (ctrl+s to save)")
            yield TextArea(self.note, id="note", language="markdown")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Save", variant="primary", id="save")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save":
            self.action_save()
        else:
            self.action_cancel()

    def action_save(self) -> None:
        self.dismiss(self.query_one("#note", TextArea).text)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmScreen(ModalScreen[bool]):
    """Yes/no as a short list; "No" is highlighted. y, n and Esc work directly."""

    SCOPED_CSS = False  # so the centring rule applies to the screen itself
    DEFAULT_CSS = DIALOG_CSS
    BINDINGS = [
        Binding("escape,n", "answer(False)", "No"),
        Binding("y", "answer(True)", "Yes"),
    ]

    def __init__(self, question: str):
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.question)
            yield OptionList(Option("(n) No", id="no"), Option("(y) Yes", id="yes"))
            yield Label("↑↓ and Enter, or press the key", classes="hint")

    def on_mount(self) -> None:
        self.query_one(OptionList).highlighted = 0
        self.query_one(OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(event.option.id == "yes")

    def action_answer(self, answer: bool) -> None:
        self.dismiss(answer)


class JournalScreen(ModalScreen[tuple[str, str] | None]):
    """Log a piece of work. Dismisses with (text, rating) or None."""

    SCOPED_CSS = False  # so the centring rule applies to the screen itself
    DEFAULT_CSS = DIALOG_CSS + """
    JournalScreen RadioSet {
        layout: horizontal;
        margin-top: 1;
    }
    """
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, heading: str, entry: JournalEntry | None = None):
        super().__init__()
        self.heading = heading
        self.entry = entry

    def compose(self) -> ComposeResult:
        rating = self.entry.rating if self.entry else "GREEN"
        with Vertical(classes="dialog"):
            yield Label(self.heading)
            yield Input(self.entry.text if self.entry else "", placeholder="What did you do?", id="text")
            with RadioSet(id="rating"):
                for r in RATINGS:
                    yield RadioButton(r, value=r == rating, name=r)
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Save", variant="primary", id="save")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save":
            self.action_save()
        else:
            self.action_cancel()

    def on_input_submitted(self) -> None:
        self.action_save()

    def action_save(self) -> None:
        text = self.query_one("#text", Input).value.strip()
        if not text:
            self.notify("Write what you did", severity="warning")
            return
        pressed = self.query_one("#rating", RadioSet).pressed_button
        self.dismiss((text, pressed.name if pressed else "GREEN"))

    def action_cancel(self) -> None:
        self.dismiss(None)


class PeriodScreen(ModalScreen[report.Period | None]):
    """Ask which weeks the report should cover."""

    SCOPED_CSS = False  # so the centring rule applies to the screen itself
    DEFAULT_CSS = DIALOG_CSS
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label("Report period")
            yield Input("last", id="period")
            yield Label(report.PERIOD_HELP)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        try:
            self.dismiss(report.parse_period(event.value))
        except ValueError as exc:
            self.notify(str(exc), severity="error")

    def action_cancel(self) -> None:
        self.dismiss(None)


async def mail_report(screen: Screen, config: Config, store: Store, period: str, text: str,
                      before_send=lambda: None, title: str = "Email the report to") -> bool:
    """Mail a report: pick the address, check the preview, confirm, send, record it. Nothing goes out
    unasked. ``before_send()`` runs once it's decided to send (the report screen saves the file). True if sent."""
    app = screen.app
    cfg = config.mail
    choices = []
    if cfg.test_to:
        choices.append(("t", f"test: {cfg.test_to}"))
    if cfg.to:
        choices.append(("l", f"the list: {cfg.to}" + (f" (cc {', '.join(cfg.cc)})" if cfg.cc else "")))
    choices += [("o", "another address…"), ("d", "dry run: show the email, send nothing"), ("c", "cancel")]
    key = await app.push_screen_wait(ChoiceScreen(title, choices, "t" if cfg.test_to else "d"))
    if key in ("c", backport.ABORT):
        return False
    try:
        if key == "o":
            address = (await app.push_screen_wait(TextScreen("Send it to which address?")) or "").strip()
            if not address:
                return False
            to = mail.target(cfg, "other", address)
        elif key == "d":
            to = mail.target(cfg, "test") if cfg.test_to else mail.target(cfg, "list")
        else:
            to = mail.target(cfg, "test" if key == "t" else "list")
        msg = mail.build_message(cfg, text, to, await mail.sender(cfg))
    except SourceError as exc:
        screen.notify(str(exc), title="Can't mail the report", severity="error", timeout=20)
        return False
    if key == "d":
        try:
            settings = await mail.pretend(cfg)
        except SourceError as exc:
            settings = f"msmtp --pretend failed: {exc}"
        await app.push_screen_wait(ViewScreen(
            "Dry run: nothing is sent",
            f"DRY RUN: this is what would go to {to.label}; nothing was sent.\n\n"
            f"{mail.preview(cfg, msg, to)}\n\n=== msmtp --pretend (no connection made)\n{settings}"))
        return False
    before = [s for s in store.sent(period) if s["kind"] == to.kind and (to.kind != "other" or s["recipients"] == to.label)]
    again = f" It was already sent there {before[-1]['sent_at'][:16].replace('T', ' ')} (UTC)." if before else ""
    if not await app.push_screen_wait(SendScreen(to.label, mail.preview(cfg, msg, to),
                                                 f"   ·  {again.strip()}" if again else "")):
        screen.notify("Not sent.")
        return False
    if to.kind == "list":  # the list: one more step, typed
        typed = await app.push_screen_wait(TextScreen(
            f"This mails the report to {to.label}.{again} Type send to go ahead:"))
        if (typed or "").strip().lower() != "send":
            screen.notify("Not sent.")
            return False
    before_send()
    screen.notify(f"Sending to {to.label}…")
    try:
        await mail.send(cfg, msg, to)
    except SourceError as exc:
        screen.notify(str(exc), title="Not sent", severity="error", timeout=30)
        return False
    store.record_sent(period, to.kind, to.label, msg["Subject"], msg["Message-ID"], text)
    screen.notify(f"Sent to {to.label}.", title="Report mailed")
    return True


class ReportScreen(Screen):
    """Edit the weekly report draft and save it as a .txt file."""

    DEFAULT_CSS = """
    ReportScreen #heading {
        padding: 0 1;
        background: $accent;
        width: 100%;
    }
    ReportScreen TextArea {
        height: 1fr;
    }
    ReportScreen #report {
        width: 1fr;
    }
    ReportScreen #kernel-pane {
        width: 1fr;
        display: none;
        border-left: solid $accent;
    }
    ReportScreen #kernel-pane.shown {
        display: block;
    }
    ReportScreen #kernel-pane Label {
        padding: 0 1;
        color: $text-muted;
    }
    ReportScreen #ask-box {
        height: auto;
        display: none;
        padding: 0 1;
        border-top: solid $accent;
    }
    ReportScreen #ask-box.shown {
        display: block;
    }
    ReportScreen #ask-label {
        color: $text-muted;
    }
    """
    BINDINGS = [
        Binding("ctrl+s", "save", "Save .txt", priority=True),
        Binding("ctrl+r", "regenerate", "Regenerate", priority=True),
        Binding("ctrl+g", "regenerate(True)", "AI write", priority=True),
        Binding("ctrl+k", "toggle_kernel", "Kernel info", priority=True),
        Binding("ctrl+a", "ask", "Ask AI", priority=True),
        Binding("ctrl+e", "email", "Email…", priority=True),
        Binding("escape", "close", "Close", priority=True),
    ]

    def __init__(self, config: Config, store: Store, period: report.Period):
        super().__init__()
        self.config = config
        self.store = store
        self.period = period
        self.path = report.report_path(config, period)
        self.saved_text: str | None = None
        self.loading = False
        self.facts = ""  # what the AI was given for the items, for changing the report on request
        self.reviser = None  # ai.Reviser: the conversation about changes, kept while the screen is open

    def compose(self) -> ComposeResult:
        yield Label(self.heading(), id="heading")
        with Horizontal():
            yield TextArea(id="report", soft_wrap=False, show_line_numbers=False)
            with Vertical(id="kernel-pane"):
                yield Label("What the AI gets from kernel-source (read-only; ctrl+k hides it)")
                yield TextArea(id="kernel-info", read_only=True, soft_wrap=True, show_line_numbers=False)
        with Vertical(id="ask-box"):
            yield Label("", id="ask-label")
            yield Input(id="ask", placeholder="e.g. make the CVE items shorter; say bug 123 waits for the customer")
        yield Footer()

    ASK_LABEL = "Ask the AI to change the report (Enter sends, ctrl+z in the report undoes, Esc hides this)"

    def action_ask(self) -> None:
        if self.loading:
            return
        if not self.config.ollama.enabled:
            self.notify(f"Set model under [ollama] in {self.config.path}", title="AI writing is off",
                        severity="warning")
            return
        self.query_one("#ask-label", Label).update(self.ASK_LABEL)
        self.query_one("#ask-box").add_class("shown")
        self.query_one("#ask", Input).focus()

    def hide_ask(self) -> None:
        self.query_one("#ask-box").remove_class("shown")
        self.editor.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "ask":
            return
        event.stop()
        if not event.value.strip():
            self.hide_ask()
            return
        if not self.loading:
            self.revise(event.value)

    @work(exclusive=True, exit_on_error=False)
    async def revise(self, request: str) -> None:
        """The model rewrites the report as asked; the result replaces the draft (ctrl+z undoes it)."""
        from dashboard import ai

        field, label = self.query_one("#ask", Input), self.query_one("#ask-label", Label)
        if self.reviser is None:
            self.reviser = ai.Reviser(self.config.ollama, self.facts, self.config.report.width)
        self.loading = True
        field.disabled = True
        self.editor.read_only = True
        label.update(f"{self.config.ollama.model} is changing the report: {request}")
        try:
            text = await self.reviser.revise(self.editor.text, request)
        except Exception as exc:  # the draft stays as it was
            logs.log.exception("changing the report failed")
            self.notify(f"{exc}", title="The report wasn't changed", severity="error", timeout=20)
            return
        finally:
            self.loading = False
            self.editor.read_only = False
            field.disabled = False
            label.update(self.ASK_LABEL)
        self.editor.replace(text, (0, 0), self.editor.document.end)  # one undo step
        field.value = ""
        field.focus()
        self.notify("Changed. Check it against the facts; ctrl+z in the report undoes it.",
                    title=self.config.ollama.model)

    def heading(self) -> str:
        text = f"Report for {self.period.label}  →  {self.path}"
        if sent := self.store.sent(self.period.label):
            last = sent[-1]
            when = datetime.fromisoformat(last["sent_at"]).astimezone().strftime("%a %Y-%m-%d %H:%M")
            text += f"  ·  mailed to {last['recipients']} {when}"
        return text

    def action_email(self) -> None:
        if self.loading:
            return
        if not self.editor.text.strip():
            self.notify("The report is empty.", severity="warning")
            return
        self.email_report()

    @work(exclusive=True, exit_on_error=False)
    async def email_report(self) -> None:
        """Mail the draft as shown: pick the address, check the preview, confirm, send. Nothing goes out unasked."""

        def save_first() -> None:  # mail what's saved, so the file matches what was sent
            if self.editor.text != self.saved_text:
                self.action_save()

        if await mail_report(self, self.config, self.store, self.period.label, self.editor.text, save_first):
            self.query_one("#heading", Label).update(self.heading())

    def show_kernel_info(self, text: str) -> None:
        self.query_one("#kernel-info", TextArea).text = text
        self.query_one("#kernel-pane").add_class("shown")

    def action_toggle_kernel(self) -> None:
        pane = self.query_one("#kernel-pane")
        if not self.query_one("#kernel-info", TextArea).text:
            self.notify("Nothing yet: ctrl+g (AI write) collects what kernel-source passes to the AI.")
            return
        pane.toggle_class("shown")

    @property
    def editor(self) -> TextArea:
        return self.query_one("#report", TextArea)

    def on_mount(self) -> None:
        if self.path.exists():
            self.saved_text = self.path.read_text()
            self.editor.text = self.saved_text
            self.notify("Loaded saved report. ctrl+r rebuilds it from scratch.")
        else:
            self.regenerate()
        self.editor.focus()

    @work(exclusive=True, exit_on_error=False)
    async def regenerate(self, use_ai: bool = False) -> None:
        self.loading = True
        before = self.editor.text
        self.editor.read_only = True
        self.editor.text = "Collecting activity…"
        model = self.config.ollama.model

        def progress(done: int, total: int) -> None:
            self.editor.text = f"{model} is writing item {done + 1} of {total}…"

        try:
            facts = []
            text, errors = await report.generate(self.config, self.store, self.period, use_ai, progress,
                                                 self.show_kernel_info, facts.append)
        except Exception as exc:  # keep the draft and the app; say what went wrong
            logs.log.exception("building the report failed")
            self.editor.text = before
            self.notify(f"{type(exc).__name__}: {exc}", title="Couldn't build the report", severity="error",
                        timeout=30)
            return
        finally:
            self.loading = False
            self.editor.read_only = False
        self.editor.text = text
        for error in errors:
            self.notify(error, title="Report incomplete", severity="error", timeout=10)
        if use_ai:
            self.facts, self.reviser = "".join(facts), None  # a new report: a new conversation about it
            self.notify("Check the AI's wording against the facts before sending.", title=model)
            self.action_ask()

    def action_regenerate(self, use_ai: bool = False) -> None:
        if self.loading:
            return
        if use_ai and not self.config.ollama.enabled:
            self.notify(f"Set model under [ollama] in {self.config.path}", title="AI writing is off",
                        severity="warning")
            return

        def confirm(yes: bool | None) -> None:
            if yes:
                self.regenerate(use_ai)

        question = "Rewrite the report with AI?" if use_ai else "Rebuild the report?"
        self.app.push_screen(ConfirmScreen(f"{question} Your edits will be lost."), confirm)

    def action_save(self) -> None:
        if self.loading:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(self.editor.text)
        self.saved_text = self.editor.text
        self.notify(f"Saved {self.path}")

    def action_close(self) -> None:
        if self.query_one("#ask-box").has_class("shown") and not self.loading:  # Esc: hide the prompt first
            self.hide_ask()
            return
        if self.loading or self.editor.text == self.saved_text:
            self.dismiss()
            return

        def confirm(yes: bool | None) -> None:
            if yes:
                self.dismiss()

        self.app.push_screen(ConfirmScreen("Close without saving the report?"), confirm)


class SendScreen(ModalScreen[bool]):
    """The email as it will go out, and the way to send it: s sends, Esc doesn't."""

    DEFAULT_CSS = """
    SendScreen {
        align: center middle;
    }
    SendScreen #send-box {
        width: 95%;
        height: 90%;
        border: thick $accent;
        background: $surface;
    }
    SendScreen TextArea {
        height: 1fr;
    }
    SendScreen #send-hint {
        padding: 0 1;
        background: $boost;
        width: 100%;
    }
    """
    BINDINGS = [Binding("s", "answer(True)", "Send"), Binding("escape,q", "answer(False)", "Don't send")]

    def __init__(self, to: str, preview: str, note: str = ""):
        super().__init__()
        self.to = to
        self.preview = preview
        self.note = note

    def compose(self) -> ComposeResult:
        with Vertical(id="send-box"):
            area = TextArea(self.preview, read_only=True, show_line_numbers=False, soft_wrap=False)
            area.border_title = f"Email to {self.to}: not sent yet"
            yield area
            yield Label(Text.assemble(("s", "bold"), f" sends it to {self.to}    ", ("Esc", "bold"),
                                      f" doesn't send{self.note}"), id="send-hint")

    def on_mount(self) -> None:
        self.query_one(TextArea).focus()

    def action_answer(self, send: bool) -> None:
        self.dismiss(send)


class SentReportsScreen(Screen):
    """The reports I mailed, newest first; Enter shows what was sent."""

    DEFAULT_CSS = """
    SentReportsScreen #heading {
        padding: 0 1;
        background: $accent;
        width: 100%;
    }
    SentReportsScreen DataTable {
        height: 1fr;
    }
    """
    BINDINGS = [Binding("escape,q", "close", "Close"), Binding("enter", "show", "Show"),
                Binding("s", "send_again", "Send again…")]

    def __init__(self, config: Config, store: Store):
        super().__init__()
        self.config = config
        self.store = store
        self.rows = store.all_sent()

    def compose(self) -> ComposeResult:
        yield Label("", id="heading")
        yield DataTable(cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns("Sent", "Period", "To", "Subject")
        self.fill()
        table.focus()

    def fill(self) -> None:
        table = self.query_one(DataTable)
        table.clear()
        self.query_one("#heading", Label).update(
            f"Mailed reports ({len(self.rows)})  ·  Enter shows what was sent  ·  s sends it again")
        for row in self.rows:
            when = datetime.fromisoformat(row["sent_at"]).astimezone().strftime("%a %Y-%m-%d %H:%M")
            to = Text(f"{row['kind']}: ", style="bold" if row["kind"] == "list" else "dim") + Text(row["recipients"])
            table.add_row(when, row["period"], to, row["subject"])
        if not self.rows:
            self.query_one("#heading", Label).update("No reports mailed yet (ctrl+e in the report screen mails one)")

    def text_of(self, row: dict) -> tuple[str, str]:
        """(title, text): the text as mailed, or for older mails the saved report file."""
        title = f"{row['subject']} → {row['recipients']}"
        if row.get("body"):
            return title, row["body"]
        path = self.config.report.path / f"weekly-report-{row['period']}.txt"
        if path.exists():
            return (f"{title} (the saved file; the mailed text wasn't kept then, so it may differ)",
                    path.read_text(errors="replace"))
        return title, f"The mailed text wasn't kept for this one, and {path} is gone.\n"

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        event.stop()
        self.action_show()

    def action_show(self) -> None:
        table = self.query_one(DataTable)
        if self.rows and table.cursor_row is not None:
            self.app.push_screen(ViewScreen(*self.text_of(self.rows[table.cursor_row])))

    def action_send_again(self) -> None:
        table = self.query_one(DataTable)
        if self.rows and table.cursor_row is not None:
            self.send_again(self.rows[table.cursor_row])

    @work(exclusive=True, exit_on_error=False)
    async def send_again(self, row: dict) -> None:
        """The same report (as it was mailed) to another address, through the usual preview and confirmation."""
        _, text = self.text_of(row)
        if not row.get("body") and not text.startswith("The mailed text wasn't kept"):
            self.notify("The mailed text wasn't kept for this one: the saved report file is sent.", timeout=8)
        elif not row.get("body"):
            self.notify(text.strip(), severity="warning")
            return
        if await mail_report(self, self.config, self.store, row["period"], text,
                             title=f"Send {row['period']} (mailed to {row['recipients']}) again to"):
            self.rows = self.store.all_sent()
            self.fill()

    def action_close(self) -> None:
        self.dismiss()


class SettingsScreen(Screen[bool]):
    """Edit config.toml. Dismisses with True when saved."""

    DEFAULT_CSS = """
    SettingsScreen #heading {
        padding: 0 1;
        background: $accent;
        width: 100%;
    }
    SettingsScreen TabbedContent {
        height: 1fr;
    }
    SettingsScreen VerticalScroll {
        padding: 0 2;
    }
    SettingsScreen .setting-label {
        margin-top: 1;
        text-style: bold;
    }
    SettingsScreen .setting-help, SettingsScreen .notes {
        color: $text-muted;
    }
    SettingsScreen .notes {
        margin-top: 1;
    }
    SettingsScreen .buttons {
        height: auto;
        margin: 1 0;
    }
    SettingsScreen .buttons Button {
        margin-right: 2;
    }
    SettingsScreen .test-result {
        margin-top: 1;
    }
    """
    BINDINGS = [
        Binding("ctrl+s", "save", "Save", priority=True),
        Binding("escape", "close", "Close", priority=True),
    ]

    def __init__(self, path):
        super().__init__()
        self.path = path
        self.initial = settings.form_values(path)

    def compose(self) -> ComposeResult:
        yield Label(f"Settings  →  {self.path}", id="heading")
        notes = settings.fallback_notes(self.initial)
        with TabbedContent():
            for section in settings.SECTIONS:
                with TabPane(section.title, id=f"settings-{section.name}"):
                    with VerticalScroll():
                        if section.help:
                            yield Static(section.help, classes="setting-help")
                        for st in section.settings:
                            value = self.initial[section.name][st.key]
                            widget_id = f"{section.name}--{st.key}"
                            yield Label(st.label, classes="setting-label")
                            if settings.kind(section, st.key) is bool:
                                yield Switch(value=bool(value), id=widget_id)
                            else:
                                shown = ", ".join(value) if isinstance(value, list) else str(value)
                                yield Input(shown, id=widget_id, password=st.secret)
                            if st.help:
                                yield Static(st.help, classes="setting-help")
                            if (section.name, st.key) == ("github", "report_repos"):
                                with Horizontal(classes="buttons"):
                                    yield Button("Choose repos…", id="pick-github-repos")
                            if (section.name, st.key) == ("obs", "home_packages"):
                                with Horizontal(classes="buttons"):
                                    yield Button("Choose packages…", id="pick-home-packages")
                            if (section.name, st.key) == ("git", "repos"):
                                with Horizontal(classes="buttons"):
                                    yield Button("Add repository…", id="pick-git-repo")
                        yield Static("\n".join(notes[section.name]), classes="notes", id=f"notes-{section.name}")
                        with Horizontal(classes="buttons"):
                            if section.name in settings.TESTS:
                                yield Button("Test", id=f"test-{section.name}")
                            yield Button("Save", variant="primary", id=f"save-{section.name}")
                        yield Static("", classes="test-result", id=f"result-{section.name}")
        yield Footer()

    def collect(self) -> dict[str, dict]:
        """Typed values from the form. Raises ValueError for bad input."""
        values: dict[str, dict] = {}
        for section in settings.SECTIONS:
            values[section.name] = {}
            for st in section.settings:
                widget = self.query_one(f"#{section.name}--{st.key}")
                raw = widget.value
                values[section.name][st.key] = settings.parse_value(section, st.key, raw)
        return values

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        if button_id.startswith("test-"):
            self.run_test(button_id.removeprefix("test-"))
        elif button_id.startswith("save-"):
            self.action_save()
        elif button_id == "pick-github-repos":
            self.pick_repos()
        elif button_id == "pick-git-repo":
            self.pick_git_repo()
        elif button_id == "pick-home-packages":
            self.pick_home_packages()

    def pick_git_repo(self) -> None:
        """Add a local git repository to [git] repos, chosen in a directory tree."""
        field = self.query_one("#git--repos", Input)

        def chosen(path: str | None) -> None:
            if not path:
                return
            repos = [r.strip() for r in field.value.split(",") if r.strip()]
            resolved = {Path(r).expanduser().resolve() for r in repos}
            if Path(path).expanduser().resolve() in resolved:
                self.notify(f"{path} is already in the list", severity="warning")
                return
            field.value = ", ".join(repos + [path])

        self.app.push_screen(GitRepoPicker(), chosen)

    def pick_repos(self) -> None:
        """Choose report_repos from a list of the accounts' repositories."""
        try:
            values = self.collect()
        except ValueError as exc:
            self.notify(str(exc), severity="error")
            return
        cfg = settings.section_config(settings.SECTION["github"], values["github"])
        if not cfg.accounts:
            self.notify("Add your account(s) above first.", severity="warning")
            return

        def chosen(repos: list[str] | None) -> None:
            if repos is not None:
                self.query_one("#github--report_repos", Input).value = ", ".join(repos)

        from dashboard.sources import github

        self.app.push_screen(ChecklistPicker("Repositories whose work goes into the weekly report",
                                             lambda: github.repos(cfg), cfg.report_repos, "public repositories"),
                             chosen)

    def pick_home_packages(self) -> None:
        """Choose which packages of the OBS home projects are tracked."""
        try:
            values = self.collect()
        except ValueError as exc:
            self.notify(str(exc), severity="error")
            return
        from dashboard.config import _oscrc_user
        from dashboard.sources import obs

        cfg = settings.section_config(settings.SECTION["obs"], values["obs"])
        cfg.user = cfg.user or _oscrc_user(cfg.apiurl)
        if not cfg.user:
            self.notify("No OBS user: set one above (or in oscrc) first.", severity="warning")
            return

        def chosen(packages: list[str] | None) -> None:
            if packages is not None:
                self.query_one("#obs--home_packages", Input).value = ", ".join(packages)

        self.app.push_screen(ChecklistPicker(
            f"Packages in home:{cfg.user} to track", lambda: obs.home_package_choices(cfg), cfg.home_packages,
            "packages", note="Ticked packages are tracked (tab and report). With none ticked, all of them are."),
            chosen)

    @work(group="settings-test", exit_on_error=False)
    async def run_test(self, name: str) -> None:
        result = self.query_one(f"#result-{name}", Static)
        try:
            values = self.collect()
        except ValueError as exc:
            result.update(Text(str(exc), style="red"))
            return
        result.update(Text("Testing…", style="dim"))
        try:
            message = await settings.TESTS[name](values[name])
        except settings.TestFailed as exc:
            result.update(Text(f"✗ {exc}", style="bold red"))
        except Exception as exc:  # network errors and the like
            result.update(Text(f"✗ {type(exc).__name__}: {exc}", style="bold red"))
        else:
            result.update(Text(f"✓ {message}", style="bold green"))

    def action_save(self) -> None:
        try:
            values = self.collect()
            settings.save(self.path, values)
        except ValueError as exc:
            self.notify(str(exc), severity="error")
            return
        self.dismiss(True)

    def on_mount(self) -> None:
        self.opened_with = self.collect()

    def action_close(self) -> None:
        try:
            unchanged = self.collect() == self.opened_with
        except ValueError:
            unchanged = False
        if unchanged:
            self.dismiss(False)
            return

        def confirm(yes: bool | None) -> None:
            if yes:
                self.dismiss(False)

        self.app.push_screen(ConfirmScreen("Close settings without saving?"), confirm)


def is_git_repo(path: Path) -> bool:
    """A working tree's top directory (.git is a directory, or a file in a worktree or submodule)."""
    return (path / ".git").exists()


def short_path(path: Path) -> str:
    home = Path.home()
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) and path != home else str(path)


class RepoTree(DirectoryTree):
    """Directories only (no hidden ones); git repositories are marked."""

    def filter_paths(self, paths):
        return [p for p in paths if not p.name.startswith(".") and p.is_dir()]

    def render_label(self, node, base_style, style):
        label = super().render_label(node, base_style, style)
        path = node.data.path if node.data else None
        if path is not None and is_git_repo(path):
            label.append("  git", style="bold green")
        return label


class GitRepoPicker(ModalScreen[str | None]):
    """Pick a directory that is a git repository: browse the tree, or type a path."""

    SCOPED_CSS = False
    DEFAULT_CSS = DIALOG_CSS + """
    GitRepoPicker RepoTree {
        height: 24;
        margin-top: 1;
    }
    GitRepoPicker #git-path-state {
        margin-top: 1;
    }
    """
    BINDINGS = [Binding("escape", "cancel", "Cancel"), Binding("ctrl+s", "add", "Add", priority=True)]

    def __init__(self, start: Path | None = None):
        super().__init__()
        self.start = start or Path.home()
        self.current: Path | None = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label("Add a local git repository")
            yield Input(placeholder="or type a path (Enter jumps there)", id="git-path", compact=True)
            yield RepoTree(str(self.start), id="git-tree")
            yield Static("", id="git-path-state")
            yield Label("↑↓ move · Enter opens a directory · ctrl+s adds the highlighted repository · Esc cancels",
                        classes="hint")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="git-cancel")
                yield Button("Add", variant="primary", id="git-add", disabled=True)

    def on_mount(self) -> None:
        self.query_one(RepoTree).focus()

    def choose(self, path: Path | None) -> None:
        """The candidate: Add is enabled only for a git repository."""
        self.current = path
        ok = path is not None and path.is_dir() and is_git_repo(path)
        self.query_one("#git-add", Button).disabled = not ok
        state = self.query_one("#git-path-state", Static)
        if path is None:
            state.update("")
        elif ok:
            state.update(Text(f"✓ {short_path(path)} is a git repository", style="green"))
        else:
            state.update(Text(f"✗ {short_path(path)} isn't a git repository (no .git)", style="dim"))

    def on_tree_node_highlighted(self, event) -> None:
        data = event.node.data
        self.choose(data.path if data is not None else None)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        path = Path(event.value.strip()).expanduser()
        if not path.is_dir():
            self.query_one("#git-path-state", Static).update(Text(f"✗ {event.value} isn't a directory", style="red"))
            return
        tree = self.query_one(RepoTree)
        tree.path = path.resolve()  # browse from there
        tree.focus()
        self.choose(path.resolve())

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.action_add() if event.button.id == "git-add" else self.action_cancel()

    def action_add(self) -> None:
        if self.current is not None and self.current.is_dir() and is_git_repo(self.current):
            self.dismiss(short_path(self.current.resolve()))
        else:
            self.app.bell()

    def action_cancel(self) -> None:
        self.dismiss(None)


class ChecklistPicker(ModalScreen[list[str] | None]):
    """Tick entries of a list loaded in the background (GitHub repositories, OBS packages, ...).

    ``load()`` returns [{"name", "description", "why"}]. Patterns like owner/* are kept as they are;
    entries chosen earlier that aren't listed any more stay chosen. Dismisses with the chosen names.
    """

    SCOPED_CSS = False
    DEFAULT_CSS = DIALOG_CSS + """
    ChecklistPicker SelectionList {
        height: auto;
        max-height: 24;
        margin-top: 1;
    }
    """
    BINDINGS = [Binding("escape", "cancel", "Cancel"), Binding("ctrl+s", "done", "Done", priority=True)]

    def __init__(self, title: str, load, chosen: list[str], noun: str = "entries", note: str = ""):
        super().__init__()
        self.title_text = title
        self.loader = load
        self.noun = noun
        self.note = note
        self.patterns = [r for r in chosen if "/" not in r or any(c in r for c in "*?[")]
        self.chosen = {r for r in chosen if r not in self.patterns}
        self.repos: list[dict] = []

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.title_text)
            if self.note:
                yield Static(self.note, classes="hint")
            yield Input(placeholder="filter", id="repo-filter", compact=True)
            yield Static(f"Loading the {self.noun}…", id="repo-status")
            yield SelectionList[str](id="repo-list")
            kept = f"  ·  kept as they are: {', '.join(self.patterns)}" if self.patterns else ""
            yield Label(f"space ticks · ctrl+s done · Esc cancels{kept}", classes="hint")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="repo-cancel")
                yield Button("Done", variant="primary", id="repo-done")

    def on_mount(self) -> None:
        self.load()

    @work(exit_on_error=False)
    async def load(self) -> None:
        status = self.query_one("#repo-status", Static)
        try:
            self.repos = await self.loader()
        except SourceError as exc:
            status.update(Text(str(exc), style="bold red"))
            return
        listed = {r["name"].lower() for r in self.repos}
        self.repos = [{"name": n, "description": "", "why": "chosen before"}
                      for n in sorted(self.chosen) if n.lower() not in listed] + self.repos
        status.update(f"{len(self.repos)} {self.noun}")
        self.show()
        self.query_one("#repo-list").focus()

    def show(self) -> None:
        words = self.query_one("#repo-filter", Input).value.lower().split()
        chosen = {c.lower() for c in self.chosen}
        selections = []
        for repo in self.repos:
            text = f"{repo['name']} {repo['description']} {repo['why']}".lower()
            if all(w in text for w in words):
                label = Text(repo["name"], style="bold")
                label.append(f"  {repo['why']}", style="dim")
                if repo["description"]:
                    label.append(f"  {repo['description'][:60]}", style="dim italic")
                selections.append(Selection(label, repo["name"], repo["name"].lower() in chosen))
        widget = self.query_one("#repo-list", SelectionList)
        widget.clear_options()
        widget.add_options(selections)
        if selections:
            widget.highlighted = 0

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "repo-filter" and self.repos:
            self.show()

    def on_selection_list_selection_toggled(self, event: SelectionList.SelectionToggled) -> None:
        name = event.selection.value
        if name in self.chosen:
            self.chosen.discard(name)
        else:
            self.chosen = {c for c in self.chosen if c.lower() != name.lower()} | {name}

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.action_done() if event.button.id == "repo-done" else self.action_cancel()

    def action_done(self) -> None:
        listed = [r["name"] for r in self.repos if r["name"] in self.chosen]
        others = sorted(self.chosen - set(listed))
        self.dismiss(self.patterns + listed + others)

    def action_cancel(self) -> None:
        self.dismiss(None)


RepoPicker = ChecklistPicker  # the GitHub report repositories use it as it is


class ChoiceScreen(ModalScreen[str]):
    """A question with a list of answers, one per line; dismisses with the chosen key.

    ↑/↓ and Enter pick one, and each answer's key picks it directly. The default is
    highlighted.
    """

    SCOPED_CSS = False  # so the centring rule applies to the screen itself
    DEFAULT_CSS = DIALOG_CSS
    BINDINGS = [Binding("escape", "back_out", "Abort")]

    def __init__(self, question: str, choices: list[tuple[str, str]], default: str):
        super().__init__()
        self.question = question
        self.choices = choices
        self.default = default

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.question)
            yield OptionList(*(Option(f"({key}) {label}", id=key) for key, label in self.choices))
            yield Label("↑↓ and Enter, or press the key; Esc to abort", classes="hint")

    def on_mount(self) -> None:
        options = self.query_one(OptionList)
        keys = [key for key, _ in self.choices]
        options.highlighted = keys.index(self.default) if self.default in keys else 0
        options.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(event.option.id)

    def action_back_out(self) -> None:
        self.dismiss(backport.ABORT)  # the backport asks whether to abort

    def on_key(self, event) -> None:
        if event.character and any(event.character == k for k, _ in self.choices):
            event.stop()
            self.dismiss(event.character)


class PasswordScreen(ModalScreen[str | None]):
    """A passphrase or password, asked for by ssh, git or osc. Dismisses with it, or None."""

    SCOPED_CSS = False  # so the centring rule applies to the screen itself
    DEFAULT_CSS = DIALOG_CSS
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, prompt: str, secret: bool = True, why: str = ""):
        super().__init__()
        self.prompt = prompt
        self.secret = secret
        self.why = why

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            if self.why:
                yield Label(self.why, classes="hint")
            yield Label(self.prompt)
            yield Input(password=self.secret, id="secret")
            yield Label("Enter sends it, Esc cancels. The dashboard doesn't store or log it.", classes="hint")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class TextScreen(ModalScreen[str]):
    SCOPED_CSS = False  # so the centring rule applies to the screen itself
    DEFAULT_CSS = DIALOG_CSS
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def action_cancel(self) -> None:
        self.dismiss("")

    def __init__(self, question: str):
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.question)
            yield Input(id="text")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)


class ViewScreen(ModalScreen[None]):
    """Read-only text, e.g. a patch."""

    DEFAULT_CSS = """
    ViewScreen {
        align: center middle;
    }
    ViewScreen TextArea {
        width: 95%;
        height: 90%;
        border: thick $accent;
    }
    """
    BINDINGS = [Binding("escape,q", "close", "Close")]

    def __init__(self, title: str, text: str):
        super().__init__()
        self.title_text = title
        self.text = text

    def compose(self) -> ComposeResult:
        area = TextArea(self.text, read_only=True, show_line_numbers=False, soft_wrap=False)
        area.border_title = f"{self.title_text} (Esc closes)"
        yield area

    def action_close(self) -> None:
        self.dismiss(None)


class BackportDialog(ModalScreen[dict | None]):
    """What to backport where. Dismisses with {branch, commits, refs, mainline} or None."""

    SCOPED_CSS = False  # so the centring rule applies to the screen itself
    DEFAULT_CSS = DIALOG_CSS
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, plan: backport.CvePlan | None = None, suffix: str = "-for-next",
                 fixes: dict[str, str] | None = None):
        super().__init__()
        self.plan = plan
        self.suffix = suffix
        self.known = plan.commits if plan else fixes or {}  # branch -> commits to fill in

    def compose(self) -> ComposeResult:
        plan = self.plan
        branch = next(iter(sorted(self.known) if plan else self.known), "")
        with Vertical(classes="dialog"):
            yield Label(f"Backport {plan.cve}" if plan else "Backport upstream commits")
            if plan and plan.commits:
                needed = ", ".join(f"{b} ({plan.check.needed.get(b, '')} {sha[:12]})"
                                   for b, sha in sorted(plan.commits.items()))
                yield Static(f"check-kernel-fix: {needed}", classes="setting-help")
            elif self.known:
                needed = ", ".join(f"{b} ({len(shas.split())})" for b, shas in self.known.items())
                yield Static(f"git-fixes: {needed}", classes="setting-help")
            elif plan:
                yield Static(f"check-kernel-fix names no branch: {plan.check.summary or 'no result yet'}",
                             classes="setting-help")
            yield Label(f"Target branch (work goes to <branch>{self.suffix}, never pushed)")
            yield Input(branch, id="branch", placeholder="e.g. SL-16.0")
            yield Label("Upstream commits (space separated; empty: the CVE's commit for that branch)")
            yield Input(self.known.get(branch, ""), id="commits")
            yield Label("References")
            yield Input(plan.refs if plan else "git-fixes", id="refs")
            yield Label("Patch-mainline (only if a commit isn't in a release tag yet)")
            yield Input("", id="mainline")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Start", variant="primary", id="start")

    def on_input_changed(self, event: Input.Changed) -> None:
        # Follow the branch with the CVE's commit (or the git-fixes) for it.
        if event.input.id == "branch" and self.known:
            commits = self.query_one("#commits", Input)
            if not commits.value or commits.value in self.known.values():
                commits.value = self.known.get(event.value.strip(), "")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "start":
            self.start()
        else:
            self.dismiss(None)

    def on_input_submitted(self) -> None:
        self.start()

    def start(self) -> None:
        values = {name: self.query_one(f"#{name}", Input).value.strip()
                  for name in ("branch", "commits", "refs", "mainline")}
        if not values["branch"] or not values["commits"]:
            self.notify("Needs a branch and at least one commit", severity="warning")
            return
        values["commits"] = values["commits"].split()
        self.dismiss(values)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ScreenUi:
    """The Ui protocol of dashboard.backport: the log goes to the screen, questions are dialogs."""

    def __init__(self, screen: Screen, viewer: str = "", diff_viewer: str = "", editor: str = "",
                 ollama=None):
        self.screen = screen
        self.ollama = ollama  # set: patches open in the dashboard's viewer (with an AI review), not in ``viewer``
        self.viewer = backport.viewer_command(viewer)
        self.diff_viewer = diff_viewer
        self.editor = editor

    async def edit(self, path) -> bool:
        argv = backport.editor_command(self.editor, path)
        if not argv:
            return False
        try:
            with self.screen.app.suspend():  # the editor gets the terminal, then the TUI comes back
                return backport.run_editor(argv)
        except Exception:  # e.g. SuspendNotSupported when there is no real terminal
            return False

    def log(self, text: str, style: str = "") -> None:
        self.screen.query_one(RichLog).write(Text(text, style=style))
        if text.strip() and hasattr(self.screen, "step"):
            self.screen.step(text.strip())

    async def ask(self, question: str, choices: list[tuple[str, str]], default: str) -> str:
        self.log(question, "yellow")  # the dialog goes away; the question (often an error) stays in the log
        return await self.screen.app.push_screen_wait(ChoiceScreen(question, choices, default))

    async def text(self, question: str) -> str:
        return await self.screen.app.push_screen_wait(TextScreen(question))

    async def prompt(self, question: str) -> str:
        return await self.screen.prompt(question)

    async def view(self, title: str, text: str, remake=None, sha: str = "", linux=None) -> None:
        if self.ollama is not None:
            from dashboard.review import Subject
            from dashboard.viewer import ViewerScreen

            subject = Subject("kernel", title, text, sha=sha, linux=linux if sha else None)
            await self.screen.app.push_screen_wait(ViewerScreen(title, subject, self.ollama, remake=remake))
            return
        if self.viewer:
            # Hand the terminal to the viewer (tig gives syntax highlighting), then come back.
            try:
                with self.screen.app.suspend():
                    shown = backport.run_viewer(self.viewer, text)
            except Exception:  # e.g. SuspendNotSupported when there is no real terminal
                shown = False
            if shown:
                return
        await self.screen.app.push_screen_wait(ViewScreen(title, text))

    async def compare(self, title: str, left, right) -> None:
        if argv := backport.diff_command(self.diff_viewer, left, right):
            try:
                with self.screen.app.suspend():
                    shown = backport.run_command(argv)
            except Exception:  # e.g. SuspendNotSupported when there is no real terminal
                shown = False
            if shown:
                return
        text = backport.side_by_side_text(left.read_text(errors="replace"), right.read_text(errors="replace"),
                                          max(80, self.screen.app.size.width - 6))
        await self.screen.app.push_screen_wait(ViewScreen(title, text))


class BackportScreen(Screen):
    """Runs a backport and shows its log; questions come up as dialogs."""

    DEFAULT_CSS = """
    BackportScreen #heading {
        padding: 0 1;
        background: $accent;
        width: 100%;
    }
    BackportScreen RichLog {
        height: 1fr;
    }
    BackportScreen #prompt-box {
        height: auto;
        display: none;
        margin-top: 1;
        padding: 1 1 0 1;
        border-top: solid $panel-lighten-2;
    }
    BackportScreen #prompt-box.active {
        display: block;
    }
    BackportScreen #prompt-label {
        color: $text-muted;
    }
    BackportScreen #activity {
        height: 1;
        padding: 0 1;
        background: $boost;
        display: none;
    }
    BackportScreen #activity.busy {
        display: block;
    }
    """
    BINDINGS = [Binding("escape", "close", "Close / abort")]

    def __init__(self, config: Config, request: dict):
        super().__init__()
        self.config = config
        self.request = request
        self.running = False
        self._prompt: asyncio.Future | None = None  # waiting for a line typed under the log
        self.started = self.step_started = time.monotonic()
        self.step_text = "starting…"

    def compose(self) -> ComposeResult:
        branch = self.request["branch"]
        yield Label(f"Backport to {branch}{self.config.kernel.branch_suffix} (local only, never pushed)",
                    id="heading")
        yield RichLog(wrap=True, markup=False, highlight=False)
        with Vertical(id="prompt-box"):
            yield Label("", id="prompt-label")
            yield Input(id="prompt")
        yield Static("", id="activity")
        yield Footer()

    def step(self, text: str) -> None:
        """A log line: what it's doing now."""
        self.step_text = " ".join(text.split())
        self.step_started = time.monotonic()

    def busy(self) -> bool:
        """Working, rather than waiting for me (a question, a viewer, the input under the log)."""
        return self.running and self.app.screen is self and self._prompt is None

    def show_activity(self) -> None:
        bar = self.query_one("#activity", Static)
        busy = self.busy()
        bar.set_class(busy, "busy")
        if not busy:
            return
        now = time.monotonic()
        clock = lambda s: f"{int(s) // 60}:{int(s) % 60:02d}"  # noqa: E731
        times = f"  {clock(now - self.step_started)}  (total {clock(now - self.started)})"
        width = max(20, self.size.width - len(times) - 6)
        text = self.step_text if len(self.step_text) <= width else self.step_text[:width - 1] + "…"
        bar.update(Text.assemble((spinner_frame() + " ", "bold cyan"), text,
                                 (times, "dim")))

    async def prompt(self, question: str) -> str:
        """Ask for a line in the input under the log; "" when the user is done (empty line or Esc)."""
        self._prompt = asyncio.get_running_loop().create_future()
        self.query_one("#prompt-label", Label).update(f"{question}  (Enter sends; empty line or Esc continues)")
        box = self.query_one("#prompt-box")
        box.add_class("active")
        field = self.query_one("#prompt", Input)
        field.value = ""
        field.focus()
        try:
            return await self._prompt
        finally:
            self._prompt = None
            box.remove_class("active")
            self.query_one(RichLog).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "prompt" and self._prompt and not self._prompt.done():
            event.stop()
            self._prompt.set_result(event.value)

    def on_mount(self) -> None:
        self.ui = ScreenUi(self, self.config.kernel.viewer, self.config.kernel.diff_viewer, self.config.kernel.editor,
                           ollama=self.config.ollama)
        self.worker = self.run_backport()
        self.set_interval(SPIN_INTERVAL, self.show_activity)

    @work(exclusive=True, exit_on_error=False)
    async def run_backport(self) -> None:
        self.running = True
        self.started = self.step_started = time.monotonic()
        r = self.request
        porter = backport.Backporter(self.config.kernel, r["branch"], self.ui, r["refs"] or "git-fixes",
                                     r["mainline"], ollama=self.config.ollama)
        try:
            outcomes = await porter.backport(r["commits"])
            self.ui.log("")
            for o in outcomes:
                self.ui.log(f"{o.result:12} {o.sha[:12]} {o.subject}", "bold")
            for line in await porter.summary():
                self.ui.log(line, "bold cyan")
        except backport.BackportError as exc:
            self.ui.log(str(exc), "bold red")
            self.keep_error(str(exc))
        except asyncio.CancelledError:
            self.ui.log("\nAborted. The patch being worked on was undone; commits made before stay.",
                        "bold yellow")
            raise
        except Exception as exc:  # keep the log readable instead of crashing the app
            logs.log.exception("backport failed")
            self.ui.log(f"{type(exc).__name__}: {exc}", "bold red")
            self.keep_error(f"{type(exc).__name__}: {exc}")
        finally:
            porter.close()
            self.running = False
            self.ui.log("\nDone. Esc closes.", "dim")

    def keep_error(self, text: str) -> None:
        """Into the log file and the app's error list (E, and printed on exit)."""
        logs.log.error("backport of %s failed: %s", self.request.get("branch", "?"), text)
        if hasattr(self.app, "record_error"):
            self.app.record_error(text, f"Backport to {self.request.get('branch', '?')}")

    def action_close(self) -> None:
        if self._prompt and not self._prompt.done():  # Esc in the prompt: done asking
            self._prompt.set_result("")
            return
        if not self.running:
            self.dismiss()
            return

        def confirm(yes: bool | None) -> None:
            if yes and self.running:
                self.worker.cancel()  # stops the running step; the backport undoes its patch

        self.app.push_screen(ConfirmScreen("Abort the backport? The running step is stopped and the patch "
                                           "being worked on is undone; commits already made stay."), confirm)

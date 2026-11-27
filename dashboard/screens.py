"""Modal dialogs: topics, notes, journal entries and the weekly report editor."""

from __future__ import annotations

from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Footer, Input, Label, RadioButton, RadioSet, TextArea

from dashboard import report
from dashboard.config import Config
from dashboard.models import RATINGS, JournalEntry, Topic
from dashboard.store import Store

DIALOG_CSS = """
ModalScreen {
    align: center middle;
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
            with Horizontal(classes="buttons"):
                yield Button("No", id="no")
                yield Button("Yes", variant="error", id="yes")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_answer(self, answer: bool) -> None:
        self.dismiss(answer)


class JournalScreen(ModalScreen[tuple[str, str] | None]):
    """Log a piece of work. Dismisses with (text, rating) or None."""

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
    """
    BINDINGS = [
        Binding("ctrl+s", "save", "Save .txt", priority=True),
        Binding("ctrl+r", "regenerate", "Regenerate", priority=True),
        Binding("ctrl+g", "regenerate(True)", "AI write", priority=True),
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

    def compose(self) -> ComposeResult:
        yield Label(f"Report for {self.period.label}  →  {self.path}", id="heading")
        yield TextArea(id="report", soft_wrap=False, show_line_numbers=False)
        yield Footer()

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

    @work(exclusive=True)
    async def regenerate(self, use_ai: bool = False) -> None:
        self.loading = True
        self.editor.read_only = True
        self.editor.text = "Collecting activity…"
        model = self.config.ollama.model

        def progress(done: int, total: int) -> None:
            self.editor.text = f"{model} is writing item {done + 1} of {total}…"

        try:
            text, errors = await report.generate(self.config, self.store, self.period, use_ai, progress)
        finally:
            self.loading = False
            self.editor.read_only = False
        self.editor.text = text
        for error in errors:
            self.notify(error, title="Report incomplete", severity="error", timeout=10)
        if use_ai:
            self.notify("Check the AI's wording against the facts before sending.", title=model)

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
        if self.loading or self.editor.text == self.saved_text:
            self.dismiss()
            return

        def confirm(yes: bool | None) -> None:
            if yes:
                self.dismiss()

        self.app.push_screen(ConfirmScreen("Close without saving the report?"), confirm)

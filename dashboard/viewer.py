"""A tig-like viewer for commits, issues and pull requests, with an AI review.

The text is shown as it is, coloured like tig's pager (diff headers, hunks, added and removed
lines), with a cursor line. Keys: the arrows scroll (shift: 10 lines, or 40 columns, at a time), j/k move
the cursor, space/b page, g/G top and bottom,
)/( next/previous file, }/{ (or @) next/previous hunk, ]/[ more/less context (like tig; when the
text can be made again with another context, i.e. a commit from the upstream clone), / search with
n/N, o opens the item in the browser, a asks the AI for a review, which appears in a pane below
with a prompt for follow-up questions.
"""

from __future__ import annotations

import re

from markdown_it import MarkdownIt
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.geometry import Size
from textual.screen import Screen
from textual.scroll_view import ScrollView
from textual.strip import Strip
from textual.widgets import Footer, Input, Label, Markdown, Static

from dashboard.config import OllamaConfig
from dashboard.review import Review, Subject

def markdown_parser() -> MarkdownIt:
    """CommonMark plus tables, without linkify (Textual's default needs linkify-it-py)."""
    return MarkdownIt("commonmark").enable(["table", "strikethrough"])


FILE_RE = re.compile(r"^diff --git ")
HUNK_RE = re.compile(r"^@@ ")


def style_line(line: str) -> Text:
    """One line coloured like tig's pager."""
    if line.startswith("diff --git ") or line.startswith(("--- a/", "+++ b/", "--- /dev/null", "+++ /dev/null")):
        return Text(line, style="bold yellow" if line.startswith("diff") else "bold")
    if line.startswith(("index ", "new file mode", "deleted file mode", "similarity index", "rename from",
                        "rename to", "old mode", "new mode", "Binary files")):
        return Text(line, style="dim")
    if line.startswith("@@"):
        text = Text(line, style="cyan")
        if (end := line.find("@@", 2)) > 0:
            text.stylize("magenta", end + 2)  # the function context
        return text
    if line.startswith("+"):
        return Text(line, style="green")
    if line.startswith("-"):
        return Text(line, style="red")
    if re.match(r"^commit [0-9a-f]{7,40}\b", line):
        return Text(line, style="bold yellow")
    if re.match(r"^(Author|AuthorDate|Commit|CommitDate|Date|Merge):", line):
        return Text(line, style="blue")
    if re.match(r"^(Pull request|Issue) \S+#\d+:", line):
        return Text(line, style="bold yellow")
    if re.match(r"^\s*(Fixes|Signed-off-by|Reviewed-by|Acked-by|Tested-by|Reported-by|Cc|Link|Closes|"
                r"Suggested-by|Co-developed-by|Cherry-picked from):", line, re.I):
        return Text(line, style="dim cyan")
    if re.match(r"^\S.*, \d{4}-\d\d-\d\d \d\d:\d\d( \(review: .*\))?:$", line):  # a comment's heading
        return Text(line, style="bold blue")
    if line.startswith("--- ") and line.endswith(" ---"):
        return Text(line, style="bold")
    return Text(line)


class PatchView(ScrollView, can_focus=True):
    """The text, one Text per line, rendered with the line API (big diffs stay fast), with a cursor line."""

    DEFAULT_CSS = """
    PatchView {
        height: 1fr;
    }
    """
    BINDINGS = [
        Binding("down", "roll(1)", "Scroll down", show=False),
        Binding("up", "roll(-1)", "Scroll up", show=False),
        Binding("shift+down", "roll(10)", "Scroll down fast", show=False),
        Binding("shift+up", "roll(-10)", "Scroll up fast", show=False),
        Binding("j", "move(1)", "Down", show=False),
        Binding("k", "move(-1)", "Up", show=False),
        Binding("space,pagedown", "page(1)", "Page down", show=False),
        Binding("b,pageup", "page(-1)", "Page up", show=False),
        Binding("g,home", "edge(-1)", "Top", show=False),
        Binding("G,end", "edge(1)", "Bottom", show=False),
        Binding("h,left", "sideways(-4)", "Left", show=False),
        Binding("l,right", "sideways(4)", "Right", show=False),
        Binding("shift+left", "sideways(-40)", "Left fast", show=False),
        Binding("shift+right", "sideways(40)", "Right fast", show=False),
        Binding("right_parenthesis", "jump(1, 'file')", "Next file"),
        Binding("left_parenthesis", "jump(-1, 'file')", "Prev file", show=False),
        Binding("right_curly_bracket,at", "jump(1, 'hunk')", "Next hunk"),
        Binding("left_curly_bracket", "jump(-1, 'hunk')", "Prev hunk", show=False),
        Binding("n", "next_match(1)", "Next match", show=False),
        Binding("N", "next_match(-1)", "Prev match", show=False),
    ]
    CURSOR = Style(bgcolor="grey30")

    def __init__(self, text: str, **kwargs):
        super().__init__(**kwargs)
        self.pattern = ""
        self.cursor = 0
        self.set_text(text)

    def set_text(self, text: str) -> None:
        self.raw = text.expandtabs(8).splitlines()
        self.lines = [style_line(line) for line in self.raw]
        self._cache: dict[int, Strip] = {}
        self.cursor = min(self.cursor, max(len(self.lines) - 1, 0))
        self.virtual_size = Size(max((t.cell_len for t in self.lines), default=0), len(self.lines))
        self.refresh()

    def render_line(self, y: int) -> Strip:
        index = self.scroll_offset.y + y
        width = self.scrollable_content_region.width
        if index >= len(self.lines):
            return Strip.blank(width, self.rich_style)
        strip = self._cache.get(index)
        if strip is None:
            text = self.lines[index]
            if self.pattern:
                text = text.copy()
                text.highlight_regex(re.compile(re.escape(self.pattern), re.I), "reverse")
            # Text.render leaves out the line's own style (only spans): put it under the segments.
            console = self.app.console
            segments = Segment.apply_style(text.render(console), console.get_style(text.style or ""))
            strip = Strip([seg for seg in segments if seg.text != "\n"]).simplify()
            self._cache[index] = strip
        strip = strip.crop(self.scroll_offset.x, self.scroll_offset.x + width).extend_cell_length(width)
        strip = strip.apply_style(self.rich_style)
        return strip.apply_style(self.CURSOR) if index == self.cursor and self.has_focus else strip

    def on_focus(self) -> None:
        self.refresh()

    def on_blur(self) -> None:
        self.refresh()

    def set_cursor(self, line: int, top: bool = False) -> None:
        """Move the cursor; keep it on screen (``top``: near the top, for jumps)."""
        self.cursor = max(0, min(line, len(self.lines) - 1))
        height = max(self.scrollable_content_region.height, 1)
        first = round(self.scroll_offset.y)
        if top:
            self.scroll_to(y=max(0, self.cursor - 2), animate=False)
        elif self.cursor < first:
            self.scroll_to(y=self.cursor, animate=False)
        elif self.cursor >= first + height:
            self.scroll_to(y=self.cursor - height + 1, animate=False)
        self.refresh()

    def action_move(self, step: int) -> None:
        self.set_cursor(self.cursor + step)

    def action_roll(self, step: int) -> None:
        """Scroll the text; the cursor keeps its place on screen. Where it can't scroll further, move the cursor."""
        top = round(self.scroll_offset.y)
        new = max(0, min(top + step, round(self.max_scroll_y)))
        self.scroll_to(y=new, animate=False)
        self.set_cursor(self.cursor + (new - top) if new != top else self.cursor + step)

    def action_sideways(self, step: int) -> None:
        self.scroll_to(x=max(0, round(self.scroll_offset.x) + step), animate=False)

    def action_page(self, step: int) -> None:
        height = max(self.scrollable_content_region.height, 1)
        self.scroll_to(y=max(0, round(self.scroll_offset.y) + step * height), animate=False)
        self.set_cursor(self.cursor + step * height)

    def action_edge(self, step: int) -> None:
        self.set_cursor(0 if step < 0 else len(self.lines) - 1)

    def action_jump(self, step: int, what: str) -> None:
        pattern = FILE_RE if what == "file" else HUNK_RE
        found = [n for n, line in enumerate(self.raw) if pattern.match(line)]
        targets = [n for n in found if n > self.cursor] if step > 0 else [n for n in found if n < self.cursor][::-1]
        if targets:
            self.set_cursor(targets[0], top=True)
        else:
            self.app.bell()

    def search(self, pattern: str) -> bool:
        self.pattern = pattern
        self._cache.clear()
        self.refresh()
        return self.action_next_match(1, here=self.cursor - 1)

    def action_next_match(self, step: int, here: int | None = None) -> bool:
        if not self.pattern:
            return False
        low = self.pattern.lower()
        hits = [n for n, line in enumerate(self.raw) if low in line.lower()]
        origin = self.cursor if here is None else here
        after = [n for n in hits if n > origin] if step > 0 else [n for n in hits if n < origin][::-1]
        target = after[0] if after else ((hits[0] if step > 0 else hits[-1]) if hits else None)
        if target is None:
            self.app.bell()
            self.notify(f"{self.pattern!r} not found", severity="warning")
            return False
        self.set_cursor(target)
        return True

    def position(self) -> tuple[int, int]:
        """Where the cursor is, in terms that survive a change of context: (file number, line in the file's header)."""
        files = [n for n, line in enumerate(self.raw) if FILE_RE.match(line)]
        before = [n for n in files if n <= self.cursor]
        return (len(before), self.cursor - before[-1]) if before else (0, self.cursor)

    def restore(self, place: tuple[int, int]) -> None:
        number, offset = place
        files = [n for n, line in enumerate(self.raw) if FILE_RE.match(line)]
        start = files[number - 1] if number and number <= len(files) else 0
        self.set_cursor(start + offset if not number else start, top=bool(number))


class ViewerScreen(Screen):
    """A commit, issue or pull request in the patch view, with an AI review on demand."""

    DEFAULT_CSS = """
    ViewerScreen #heading {
        padding: 0 1;
        background: $accent;
        width: 100%;
    }
    ViewerScreen #search {
        display: none;
    }
    ViewerScreen #search.active {
        display: block;
    }
    ViewerScreen #review-pane {
        display: none;
        height: 1fr;
        border-top: solid $accent;
    }
    ViewerScreen #review-pane.active {
        display: block;
    }
    ViewerScreen #review-scroll {
        height: 1fr;
        padding: 0 1;
    }
    ViewerScreen #review-status {
        color: $text-muted;
        padding: 0 1;
    }
    ViewerScreen #ask {
        margin: 1 1 0 1;
        display: none;
    }
    ViewerScreen #ask.active {
        display: block;
    }
    """
    BINDINGS = [
        Binding("q,escape", "close", "Close"),
        Binding("slash", "search", "Search"),
        Binding("a", "review", "AI review"),
        Binding("tab", "switch", "Diff/review", show=False),
        Binding("o", "open", "Open in browser"),
        Binding("right_square_bracket", "context(1)", "More context"),
        Binding("left_square_bracket", "context(-1)", "Less context"),
    ]
    CONTEXT = 3  # git's default

    def __init__(self, title: str, subject: Subject, ollama: OllamaConfig, url: str = "", remake=None,
                 no_context: str = ""):
        """``remake(context)``: the text again with that many context lines (an awaitable), if it can be made."""
        super().__init__()
        self.remake = remake
        self.context = self.CONTEXT
        self.no_context = (no_context or "The context of this text can't be changed (it isn't made from a "
                           "commit here).")
        self.title_text = title
        self.subject = subject
        self.ollama = ollama
        self.url = url
        self.review: Review | None = None
        self.conversation = ""  # the review pane's Markdown
        self.busy = False

    def compose(self) -> ComposeResult:
        yield Label(Text(self.title_text), id="heading")
        yield PatchView(self.subject.text, id="patch")
        yield Input(placeholder="search (Enter finds, n/N next/previous, Esc cancels)", id="search", compact=True)
        with Vertical(id="review-pane"):
            with VerticalScroll(id="review-scroll"):
                yield Markdown("", id="review", parser_factory=markdown_parser)
            yield Static("", id="review-status")
            yield Input(placeholder="ask about it (Enter sends, Esc back to the text)", id="ask")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(PatchView).focus()

    def check_action(self, action: str, parameters) -> bool | None:
        if action == "review":
            return bool(self.ollama.assistant_model)  # no model: no AI review key
        if action == "open":
            return bool(self.url)
        return True

    # search

    def action_search(self) -> None:
        field = self.query_one("#search", Input)
        field.add_class("active")
        field.value = self.query_one(PatchView).pattern
        field.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        if event.input.id == "search":
            event.input.remove_class("active")
            view = self.query_one(PatchView)
            view.focus()
            if event.value.strip():
                view.search(event.value.strip())
        elif event.input.id == "ask" and event.value.strip() and not self.busy:
            question = event.value.strip()
            event.input.value = ""
            self.ask(question)

    def on_key(self, event) -> None:
        if event.key == "escape" and isinstance(self.focused, Input):
            event.stop()
            event.prevent_default()
            self.focused.remove_class("active") if self.focused.id == "search" else None
            self.query_one(PatchView).focus()

    # review

    def action_review(self) -> None:
        pane = self.query_one("#review-pane")
        pane.add_class("active")
        if self.review is None:
            self.review = Review(self.ollama, self.subject, self.progress)
            self.run_review()
        elif not self.busy:
            self.focus_prompt()

    def action_switch(self) -> None:
        if self.review is None:
            return
        if isinstance(self.focused, Input):
            self.query_one(PatchView).focus()
        elif not self.busy:
            self.focus_prompt()

    def focus_prompt(self) -> None:
        ask = self.query_one("#ask", Input)
        ask.add_class("active")
        ask.focus()

    def progress(self, text: str) -> None:
        self.query_one("#review-status", Static).update(Text(text, style="dim"))

    async def show(self, markdown: str) -> None:
        self.conversation += markdown
        await self.query_one("#review", Markdown).update(self.conversation)
        self.query_one("#review-scroll").scroll_end(animate=False)

    @work(exclusive=True, group="review", exit_on_error=False)
    async def run_review(self) -> None:
        self.busy = True
        model = self.ollama.assistant_model
        self.progress(f"{model} is reviewing it" + (" (it can look at the code)" if self.review.tools else "") + "…")
        try:
            answer = await self.review.start()
        except Exception as exc:  # a failing server shouldn't take the viewer down
            self.progress("")
            await self.show(f"**The review failed:** {exc}\n\nPress `a` to try again.")
            self.review = None
            self.conversation = ""
            return
        finally:
            self.busy = False
        self.progress(f"Reviewed by {model}. Tab switches between the text and the question prompt.")
        await self.show(answer + "\n")
        self.focus_prompt()

    @work(exclusive=True, group="review", exit_on_error=False)
    async def ask(self, question: str) -> None:
        self.busy = True
        await self.show(f"\n---\n\n**You:** {question}\n\n")
        self.progress("thinking…")
        try:
            answer = await self.review.ask(question)
        except Exception as exc:
            answer = f"*(no answer: {exc})*"
        finally:
            self.busy = False
        self.progress("")
        await self.show(answer + "\n")

    def action_context(self, step: int) -> None:
        if not self.remake:
            self.notify(self.no_context, severity="warning")
            return
        context = max(0, self.context + step)
        if context != self.context:
            self.change_context(context)

    @work(exclusive=True, group="context", exit_on_error=False)
    async def change_context(self, context: int) -> None:
        try:
            text = await self.remake(context)
        except Exception as exc:
            self.notify(f"Couldn't show it with {context} lines of context: {exc}", severity="error")
            return
        self.context = context
        view = self.query_one(PatchView)
        place = view.position()
        view.set_text(text)
        view.restore(place)
        self.subject.text = text
        extra = "" if context == self.CONTEXT else f"  ·  {context} line{'s' if context != 1 else ''} of context"
        self.query_one("#heading", Label).update(Text(self.title_text + extra))

    def action_open(self) -> None:
        if self.url:
            self.app.open_url(self.url)

    def action_close(self) -> None:
        self.dismiss()

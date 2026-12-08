"""Small widgets shared by the screens."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.widgets import Label, ProgressBar


SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPIN_INTERVAL = 0.1  # seconds per frame


def spinner_frame() -> str:
    """The frame to show now; from the clock, so every spinner on the screen turns together."""
    return SPINNER[int(time.monotonic() / SPIN_INTERVAL) % len(SPINNER)]


@dataclass
class Job:
    title: str
    text: str = ""
    done: int = 0
    total: int | None = None  # None: unknown length, the bar pulses
    started: float = field(default_factory=time.monotonic)


class JobBar(Horizontal):
    """A one-line strip showing what runs in the background: "⠹ CVE check: … ▕███░░▏ 40%  0:23".

    Hidden while nothing runs. With several jobs it shows the oldest and "+N more".
    """

    DEFAULT_CSS = """
    JobBar {
        height: 1;
        display: none;
        padding: 0 1;
        background: $boost;
    }
    JobBar.busy {
        display: block;
    }
    JobBar #job-text {
        width: 1fr;
    }
    JobBar ProgressBar {
        width: auto;
        margin-left: 2;
    }
    JobBar #job-time {
        width: 6;
        margin-left: 1;
        text-align: right;
    }
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.jobs: dict[str, Job] = {}

    def compose(self) -> ComposeResult:
        yield Label(id="job-text")
        yield ProgressBar(id="job-bar", total=None, show_eta=False)
        yield Label(id="job-time")

    def on_mount(self) -> None:
        self.set_interval(SPIN_INTERVAL, self.show)

    def start(self, name: str, title: str, text: str = "", total: int | None = None) -> None:
        self.jobs[name] = Job(title, text, 0, total)
        self.show()

    def update(self, name: str, text: str | None = None, done: int | None = None,
               total: int | None = None) -> None:
        job = self.jobs.get(name)
        if job is None:
            return
        if text is not None:
            job.text = text
        if done is not None:
            job.done = done
        if total is not None:
            job.total = total
        self.show()

    def finish(self, name: str) -> None:
        self.jobs.pop(name, None)
        self.show()

    def running(self, name: str) -> bool:
        return name in self.jobs

    def show(self) -> None:
        if not self.jobs:
            self.remove_class("busy")
            return
        self.add_class("busy")
        job = next(iter(self.jobs.values()))
        more = f"  (+{len(self.jobs) - 1} more)" if len(self.jobs) > 1 else ""
        self.query_one("#job-text", Label).update(f"{spinner_frame()} {job.title}: {job.text}{more}")
        bar = self.query_one("#job-bar", ProgressBar)
        if job.total:
            bar.update(total=job.total, progress=job.done)
        else:
            bar.update(total=None)  # unknown length: the bar pulses
        seconds = int(time.monotonic() - job.started)
        self.query_one("#job-time", Label).update(f"{seconds // 60}:{seconds % 60:02d}")

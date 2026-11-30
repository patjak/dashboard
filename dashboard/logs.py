"""The dashboard's log file: failed commands, errors shown to the user, crashed workers.

``~/.local/state/dashboard/dashboard.log``, rotated at 1 MB (3 old copies). Modules log
through ``logging.getLogger("dashboard")``; nothing is written unless ``setup()`` ran,
so tests and library use stay quiet.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from dashboard.config import STATE_DIR

LOG_PATH = STATE_DIR / "dashboard.log"
log = logging.getLogger("dashboard")
# Without setup() (tests, library use) records go nowhere; never to stderr, which would
# scribble over the TUI.
log.addHandler(logging.NullHandler())
log.propagate = False
OUTPUT_LIMIT = 2000  # characters of a failed command's output to keep


def setup(path: Path = LOG_PATH) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    return path


def command_failed(args, code: int, output: str, cwd=None) -> None:
    """Record a command that exited non-zero, with the end of its output."""
    if not any(not isinstance(h, logging.NullHandler) for h in log.handlers):
        return
    shown = " ".join(str(a) for a in args)
    tail = output.strip()[-OUTPUT_LIMIT:]
    log.info("command failed (exit %s)%s: %s\n%s", code, f" in {cwd}" if cwd else "", shown, tail)

"""Mailing the weekly report with msmtp.

The message is built here (plain text, UTF-8, Date and Message-ID set) and piped to
``msmtp [-a account] --read-envelope-from -- <recipients>``, without a terminal and
with a time limit. msmtp has no dry run of its own: ``dry_run`` builds the same
message and runs ``msmtp --pretend`` (prints the account's settings, connects to
nothing) instead of sending.
"""

from __future__ import annotations

import asyncio
import email.policy
import re
import shutil
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid

from dashboard import logs
from dashboard.config import MailConfig
from dashboard.sources import SourceError, kill_tree

SEND_TIMEOUT = 120  # seconds
ADDRESS_RE = re.compile(r"^[^@\s,<>]+@[^@\s,<>]+\.[^@\s,<>]+$")


@dataclass
class Target:
    kind: str  # "test", "list" or "other"
    to: list[str]
    cc: list[str]

    @property
    def recipients(self) -> list[str]:
        return self.to + self.cc

    @property
    def label(self) -> str:
        return ", ".join(self.recipients)


def valid_address(text: str) -> bool:
    return bool(ADDRESS_RE.match(text.strip()))


def target(cfg: MailConfig, kind: str, address: str = "") -> Target:
    """Who gets it: the test address, the list (with cc), or ``address``."""
    if kind == "test":
        if not cfg.test_to:
            raise SourceError("no test address: set test_to under [mail] (Settings, Mail)")
        return Target("test", [cfg.test_to], [])
    if kind == "list":
        if not cfg.to:
            raise SourceError("no list address: set to under [mail] (Settings, Mail)")
        return Target("list", [cfg.to], list(cfg.cc))
    if not valid_address(address):
        raise SourceError(f"{address!r} isn't an email address")
    return Target("other", [address.strip()], [])


def first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def subject(cfg: MailConfig, text: str) -> str:
    return cfg.subject.replace("{first_line}", first_line(text)).strip() or "weekly report"


def build_message(cfg: MailConfig, text: str, to: Target, sender: str) -> EmailMessage:
    """The report as a plain-text email, the body exactly as written."""
    msg = EmailMessage(policy=email.policy.default)
    msg["From"] = sender
    msg["To"] = ", ".join(to.to)
    if to.cc:
        msg["Cc"] = ", ".join(to.cc)
    msg["Subject"] = subject(cfg, text)
    msg["Date"] = formatdate(localtime=True)
    domain = sender.rsplit("@", 1)[-1].strip(">") if "@" in sender else None
    msg["Message-ID"] = make_msgid(domain=domain)
    msg.set_content(text if text.endswith("\n") else text + "\n", charset="utf-8")
    return msg


def account_args(cfg: MailConfig) -> list[str]:
    return ["-a", cfg.account] if cfg.account else []


def send_command(cfg: MailConfig, to: Target) -> list[str]:
    return ["msmtp", *account_args(cfg), "--read-envelope-from", "--", *to.recipients]


def explain(output: str, code: int) -> str:
    """msmtp's complaint in a few words, plus what to do."""
    text = " ".join(output.split())
    low = text.lower()
    if "cannot locate host" in low or "name or service not known" in low:
        why = "can't resolve the mail server: is the VPN up?"
    elif "connection refused" in low or "timed out" in low or "network is unreachable" in low:
        why = "can't reach the mail server: is the VPN up?"
    elif "authentication failed" in low or "auth" in low and "fail" in low:
        why = "the mail server refused the login (check the account's password in ~/.msmtprc)"
    elif "tls" in low and ("certificate" in low or "trust" in low):
        why = "the mail server's TLS certificate isn't trusted (tls_trust_file in ~/.msmtprc)"
    elif "account" in low and "not found" in low:
        why = "msmtp has no such account (account under [mail], or ~/.msmtprc)"
    else:
        why = f"msmtp failed (exit {code})"
    return f"{why}: {text[-400:]}" if text else why


async def _msmtp(args: list[str], stdin: bytes | None = None, timeout: float = SEND_TIMEOUT) -> tuple[int, str]:
    if not shutil.which("msmtp"):
        raise SourceError("msmtp is not installed")
    # No terminal: msmtp must not ask for a password on the TUI's screen.
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, start_new_session=True)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(stdin), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        kill_tree(proc)
        if isinstance(exc, asyncio.CancelledError):
            raise
        return 124, f"msmtp didn't finish within {timeout:.0f}s (timed out)"
    return proc.returncode, out.decode(errors="replace")


async def pretend(cfg: MailConfig) -> str:
    """``msmtp --pretend``: the account's settings, without connecting (passwords aren't shown)."""
    code, out = await _msmtp(["msmtp", *account_args(cfg), "--pretend"], timeout=30)
    if code != 0:
        raise SourceError(explain(out, code))
    return "\n".join(line for line in out.splitlines() if not re.match(r"\s*password", line, re.I))


async def serverinfo(cfg: MailConfig) -> str:
    """``msmtp --serverinfo``: connects to the server and reports what it offers. Sends no mail."""
    code, out = await _msmtp(["msmtp", *account_args(cfg), "--serverinfo"], timeout=60)
    if code != 0:
        raise SourceError(explain(out, code))
    return out


async def sender(cfg: MailConfig) -> str:
    """The From address: [mail] sender, else the account's from (via msmtp --pretend)."""
    if cfg.sender:
        return cfg.sender
    found = re.search(r"^\s*from\s*=\s*(\S+)", await pretend(cfg), re.M)
    if not found:
        raise SourceError("no From address: set sender under [mail], or from in the msmtp account")
    return found.group(1)


async def send(cfg: MailConfig, msg: EmailMessage, to: Target) -> None:
    code, out = await _msmtp(send_command(cfg, to), stdin=msg.as_bytes())
    if code != 0:
        logs.command_failed(send_command(cfg, to), code, out)
        raise SourceError(explain(out, code))
    logs.log.info("mailed %r to %s (%s)", msg["Subject"], to.label, msg["Message-ID"])


def preview(cfg: MailConfig, msg: EmailMessage, to: Target) -> str:
    """What will be sent, for the user to check: headers, body, and the msmtp command."""
    headers = "\n".join(f"{k}: {v}" for k, v in msg.items() if k.lower() in ("from", "to", "cc", "subject", "date"))
    command = " ".join(send_command(cfg, to))
    return f"{headers}\n\n{msg.get_content()}\n---\nwill be sent with: {command}  (the message on stdin)"


def recipients_of(msg: EmailMessage) -> list[str]:
    return [addr for _, addr in getaddresses(msg.get_all("To", []) + msg.get_all("Cc", []))]

import asyncio
import os
from datetime import date

import pytest

from dashboard import mail, report
from dashboard.config import MailConfig
from dashboard.sources import SourceError

REPORT = "work report - pjakobsson - week 48\n\n[GREEN]\n\n- [Bug 1] Crash\n  Fixed it… in SL-16.1.\n"

FAKE_MSMTP = """#!/bin/sh
printf '%s\\n' "$@" > "$MSMTP_LOG/args"
case "$*" in
  *--pretend*) printf 'account = suse\\nhost = imap.example\\nfrom = me@suse.de\\npassword = s3cret\\n'; exit 0;;
  *--serverinfo*) printf 'SMTP server at imap.example (imap.example [10.0.0.1]), port 587:\\n'; exit 0;;
esac
cat > "$MSMTP_LOG/message"
if [ -n "$MSMTP_FAIL" ]; then echo "msmtp: cannot locate host imap.example: Name or service not known" >&2; exit 69; fi
"""


@pytest.fixture
def msmtp(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "msmtp").write_text(FAKE_MSMTP)
    (bin_dir / "msmtp").chmod(0o755)
    log = tmp_path / "msmtp-log"
    log.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("MSMTP_LOG", str(log))
    return log


CFG = MailConfig(account="suse", to="suse-labs@suse.de", test_to="me@gmail.com", cc=["boss@suse.de"])


def test_message_and_targets():
    to = mail.target(CFG, "test")
    assert to.to == ["me@gmail.com"] and to.cc == []  # cc only for the list
    assert mail.target(CFG, "list").recipients == ["suse-labs@suse.de", "boss@suse.de"]
    assert mail.target(CFG, "other", " x@y.org ").to == ["x@y.org"]
    with pytest.raises(SourceError, match="isn't an email address"):
        mail.target(CFG, "other", "not an address")
    with pytest.raises(SourceError, match="no test address"):
        mail.target(MailConfig(to="l@x.org"), "test")
    msg = mail.build_message(CFG, REPORT, mail.target(CFG, "list"), "pjakobsson@suse.de")
    assert msg["Subject"] == "work report - pjakobsson - week 48"
    assert msg["From"] == "pjakobsson@suse.de" and msg["To"] == "suse-labs@suse.de" and msg["Cc"] == "boss@suse.de"
    assert msg["Message-ID"].endswith("@suse.de>") and msg["Date"]
    assert msg.get_content() == REPORT and msg.get_content_charset() == "utf-8"
    assert mail.send_command(CFG, mail.target(CFG, "test")) == [
        "msmtp", "-a", "suse", "--read-envelope-from", "--", "me@gmail.com"]


def test_send_and_errors(msmtp, monkeypatch):
    to = mail.target(CFG, "test")
    msg = mail.build_message(CFG, REPORT, to, "pjakobsson@suse.de")
    asyncio.run(mail.send(CFG, msg, to))
    assert (msmtp / "args").read_text().split() == ["-a", "suse", "--read-envelope-from", "--", "me@gmail.com"]
    sent = (msmtp / "message").read_bytes()
    assert b"Subject: work report - pjakobsson - week 48" in sent and "Fixed it…".encode() in sent
    monkeypatch.setenv("MSMTP_FAIL", "1")
    with pytest.raises(SourceError, match="is the VPN up"):
        asyncio.run(mail.send(CFG, msg, to))


def test_pretend_hides_passwords_and_gives_the_sender(msmtp):
    shown = asyncio.run(mail.pretend(CFG))
    assert "from = me@suse.de" in shown and "s3cret" not in shown
    assert asyncio.run(mail.sender(CFG)) == "me@suse.de"
    assert asyncio.run(mail.sender(MailConfig(sender="x@suse.de"))) == "x@suse.de"
    assert (msmtp / "args").read_text().split() == ["-a", "suse", "--pretend"]
    assert not (msmtp / "message").exists()  # nothing was sent


def test_report_screen_mails_only_after_asking(msmtp, tmp_path):
    from textual.app import App

    from dashboard import screens
    from dashboard.config import load_config
    from dashboard.store import Store

    cfg = load_config(tmp_path / "config.toml")
    cfg.report.dir = str(tmp_path / "reports")
    cfg.mail = MailConfig(account="suse", sender="pjakobsson@suse.de", to="suse-labs@suse.de",
                          test_to="me@gmail.com")
    period = report.parse_period("2026-W48", date(2026, 11, 30))
    path = report.report_path(cfg, period)
    path.parent.mkdir(parents=True)
    path.write_text(REPORT)
    store = Store(":memory:")
    app = App()

    async def wait_for(pilot, cls):
        for _ in range(100):
            if isinstance(app.screen, cls):
                return
            await pilot.pause(0.02)
        raise AssertionError(f"no {cls.__name__}")

    async def run():
        async with app.run_test(size=(140, 40)) as pilot:
            screen = screens.ReportScreen(cfg, store, period)
            app.push_screen(screen)
            await pilot.pause()
            # Dry run: shows the email, sends nothing.
            await pilot.press("ctrl+e")
            await wait_for(pilot, screens.ChoiceScreen)
            await pilot.press("d")
            await wait_for(pilot, screens.ViewScreen)
            assert "DRY RUN" in app.screen.query_one("TextArea").text
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            assert not (msmtp / "message").exists()
            # The list: typing anything but "send" sends nothing.
            await pilot.press("ctrl+e")
            await wait_for(pilot, screens.ChoiceScreen)
            await pilot.press("l")
            await wait_for(pilot, screens.SendScreen)
            assert "To: suse-labs@suse.de" in app.screen.query_one("TextArea").text
            assert "s sends it to suse-labs@suse.de" in str(app.screen.query_one("#send-hint").render())
            await pilot.press("escape")  # Esc: not sent, nothing more asked
            await app.workers.wait_for_complete()
            assert not isinstance(app.screen, screens.TextScreen) and not (msmtp / "message").exists()
            await pilot.press("ctrl+e")
            await wait_for(pilot, screens.ChoiceScreen)
            await pilot.press("l")
            await wait_for(pilot, screens.SendScreen)
            await pilot.press("s")
            await wait_for(pilot, screens.TextScreen)
            await pilot.press(*"yes", "enter")
            await app.workers.wait_for_complete()
            assert not (msmtp / "message").exists() and store.sent(period.label) == []
            # The test address: the preview, s sends.
            await pilot.press("ctrl+e")
            await wait_for(pilot, screens.ChoiceScreen)
            await pilot.press("t")
            await wait_for(pilot, screens.SendScreen)
            assert "will be sent with: msmtp -a suse" in app.screen.query_one("TextArea").text
            await pilot.press("s")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "mailed to me@gmail.com" in str(screen.query_one("#heading").render())

    asyncio.run(run())
    assert (msmtp / "args").read_text().split()[-1] == "me@gmail.com"
    assert REPORT.encode() in (msmtp / "message").read_bytes().replace(b"\r\n", b"\n")
    [sent] = store.sent(period.label)
    assert sent["kind"] == "test" and sent["recipients"] == "me@gmail.com" and sent["body"] == REPORT


def test_cli_dry_run_and_needs_a_saved_report(msmtp, tmp_path, capsys):
    import argparse

    from dashboard.app import run_mail
    from dashboard.config import load_config
    from dashboard.store import Store

    cfg = load_config(tmp_path / "config.toml")
    cfg.report.dir = str(tmp_path / "reports")
    cfg.mail = MailConfig(account="suse", to="suse-labs@suse.de", test_to="me@gmail.com")
    period = report.parse_period("2026-W48", date(2026, 11, 30))
    args = argparse.Namespace(mail="list", dry_run=True, yes=False)
    assert run_mail(cfg, Store(":memory:"), period, args) == 1  # not saved yet
    assert "save the report first" in capsys.readouterr().err
    path = report.report_path(cfg, period)
    path.parent.mkdir(parents=True)
    path.write_text(REPORT)
    assert run_mail(cfg, Store(":memory:"), period, args) == 0
    out = capsys.readouterr().out
    assert "To: suse-labs@suse.de" in out and "DRY RUN: nothing was sent" in out and "s3cret" not in out
    assert not (msmtp / "message").exists()


def test_the_mailed_reports_are_listed(tmp_path):
    """M: every mailed report, newest first; Enter shows the text as mailed (older ones: the saved file)."""
    import asyncio

    from textual.app import App
    from textual.widgets import DataTable, TextArea

    from dashboard import screens
    from dashboard.config import load_config
    from dashboard.store import Store

    cfg = load_config(tmp_path / "config.toml")
    cfg.report.dir = str(tmp_path / "reports")
    cfg.report.path.mkdir(parents=True)
    (cfg.report.path / "weekly-report-2026-W47.txt").write_text("the saved W47 report\n")
    store = Store(":memory:")
    store.record_sent("2026-W47", "list", "suse-labs@suse.de", "work report - me - week 47", "<1@x>")  # before bodies
    store.record_sent("2026-W48", "test", "me@gmail.com", "work report - me - week 48", "<2@x>", "W48 as mailed\n")
    # Sent in the same second here: the later one (higher id) comes first.
    assert store.all_sent()[0]["period"] == "2026-W48"
    app = App()

    async def run():
        async with app.run_test(size=(140, 30)) as pilot:
            app.push_screen(screens.SentReportsScreen(cfg, store))
            await pilot.pause()
            assert app.screen.query_one(DataTable).row_count == 2
            await pilot.press("enter")
            await pilot.pause()
            newest = app.screen.query_one(TextArea).text
            await pilot.press("escape", "down", "enter")
            await pilot.pause()
            older = app.screen.query_one(TextArea), app.screen.query_one(TextArea).border_title
            return newest, older[0].text, older[1]

    newest, older, title = asyncio.run(run())
    assert newest == "W48 as mailed\n"
    assert older == "the saved W47 report\n" and "may differ" in title


def test_a_mailed_report_can_be_sent_again(msmtp, tmp_path):
    """s in the mailed reports: the text as mailed, to another address, after the usual preview."""
    from textual.app import App

    from dashboard import screens
    from dashboard.config import load_config
    from dashboard.store import Store

    cfg = load_config(tmp_path / "config.toml")
    cfg.report.dir = str(tmp_path / "reports")
    cfg.mail = MailConfig(account="suse", sender="me@suse.de", to="list@example.com", test_to="me@gmail.com")
    store = Store(":memory:")
    store.record_sent("2026-W48", "test", "me@gmail.com", "work report - me - week 48", "<1@x>", REPORT)
    app = App()

    async def wait_for(pilot, cls):
        for _ in range(100):
            if isinstance(app.screen, cls):
                return
            await pilot.pause(0.02)
        raise AssertionError(f"no {cls.__name__}")

    async def run():
        async with app.run_test(size=(140, 40)) as pilot:
            sent = screens.SentReportsScreen(cfg, store)
            app.push_screen(sent)
            await pilot.pause()
            await pilot.press("s")
            await wait_for(pilot, screens.ChoiceScreen)
            assert app.screen.question == "Send 2026-W48 (mailed to me@gmail.com) again to"
            await pilot.press("o")
            await wait_for(pilot, screens.TextScreen)
            await pilot.press(*"me@suse.de", "enter")
            await wait_for(pilot, screens.SendScreen)
            assert not (msmtp / "message").exists()  # nothing goes out before s
            await pilot.press("s")
            await wait_for(pilot, screens.SentReportsScreen)
            await app.workers.wait_for_complete()
            await pilot.pause()
            return sent.query_one(screens.DataTable).row_count

    assert asyncio.run(run()) == 2  # the list shows the new one
    assert (msmtp / "args").read_text().split()[-1] == "me@suse.de"
    assert REPORT.encode() in (msmtp / "message").read_bytes().replace(b"\r\n", b"\n")
    newest = store.all_sent()[0]
    assert (newest["kind"], newest["recipients"], newest["body"]) == ("other", "me@suse.de", REPORT)

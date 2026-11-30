"""Config validation, locks, logging, worker safety and the doctor."""
import asyncio
import logging
from pathlib import Path

import pytest

from dashboard import doctor, locks, logs, settings
from dashboard.config import load_config
from dashboard.sources import kernel


def test_bad_config_values_fall_back_and_are_reported(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[kernel]\nrefresh_hours = "six"\nfetch = "yes"\n[ollama]\ntemperature = 1\n[report]\nwidth = 80\n')
    config = load_config(path)
    assert config.kernel.refresh_hours == 6 and config.kernel.fetch is True  # defaults
    assert config.ollama.temperature == 1.0 and config.report.width == 80  # an int is fine for a float
    assert config.problems == ["[kernel] refresh_hours = 'six': expected a number; using the default",
                               "[kernel] fetch = 'yes': expected true or false; using the default"]


def test_broken_config_file_starts_with_defaults_and_is_kept_on_save(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[bugzilla\nemail = 'x'\n")
    config = load_config(path)
    assert len(config.problems) == 1 and "can't be read" in config.problems[0]
    values = settings.form_values(path)  # doesn't crash on the broken file
    values["bugzilla"]["email"] = "me@suse.com"
    settings.save(path, values)
    assert (tmp_path / "config.toml.broken").read_text() == "[bugzilla\nemail = 'x'\n"
    assert load_config(path).bugzilla.email == "me@suse.com"


def test_locks(tmp_path):
    path = tmp_path / "x.lock"
    first = locks.try_lock(path)
    assert first is not None and locks.holder(path).isdigit()
    assert locks.try_lock(path) is None  # held (even from the same process: separate open file)
    locks.release(first)
    again = locks.try_lock(path)
    assert again is not None
    locks.release(again)


def test_git_lock_collisions_are_explained():
    err = "error: cannot lock ref 'refs/remotes/origin/SL-16.1': Unable to create '/x/.git/refs/remotes/origin/SL-16.1.lock': File exists."
    assert kernel.git_locked(err)
    assert kernel.fetch_problem(err, 1).startswith("another git command is running in kernel-source")
    assert not kernel.git_locked("fatal: repository not found")


def test_log_file_records_failed_commands(tmp_path):
    path = logs.setup(tmp_path / "state" / "dashboard.log")
    try:
        logs.command_failed(["git", "fetch", "origin"], 128, "fatal: could not read", "/repo")
        for handler in logs.log.handlers:
            handler.flush()
        text = path.read_text()
        assert "command failed (exit 128) in /repo: git fetch origin" in text and "fatal: could not read" in text
    finally:
        for handler in list(logs.log.handlers):
            if not isinstance(handler, logging.NullHandler):
                logs.log.removeHandler(handler)
                handler.close()


def test_doctor_helpers(tmp_path):
    assert doctor._ssh_host("pjakobsson@kerncvs.suse.de:/srv/git/kernel-source.git") == "kerncvs.suse.de"
    assert doctor._ssh_host("ssh://git@github.com/x/y.git") == "github.com"
    assert doctor._ssh_host("https://git.kernel.org/pub/scm/linux.git") == "git.kernel.org"
    config = load_config(tmp_path / "config.toml")
    assert doctor.check_config(config)[0].status == "ok"
    config.problems = ["bad thing"]
    assert [(f.status, f.message) for f in doctor.check_config(config)] == [("fail", "bad thing")]
    text = doctor.render([doctor.Finding("a", "ok", "fine"), doctor.Finding("b", "fail", "broken"),
                          doctor.Finding("c", "warn", "hmm")])
    assert text.splitlines()[:3] == ["✓ a  fine", "✗ b  broken", "! c  hmm"]
    assert text.endswith("1 problem, 1 warning.")


def test_doctor_kernel_checks(tmp_path, monkeypatch):
    repo = tmp_path / "kernel-source"
    (repo / ".git").mkdir(parents=True)
    path = tmp_path / "config.toml"
    path.write_text(f'[kernel]\nrepo = "{repo}"\nuser = "me"\nlinux_git = "{tmp_path / "nolinux"}"\n'
                    'viewer = "no-such-viewer-x"\nrapid = false\n')
    config = load_config(path)
    findings = asyncio.run(doctor.check_kernel(config))
    messages = {f.message for f in findings}
    assert any("check-kernel-fix is missing" in m for m in messages)
    assert any("no upstream Linux clone" in m for m in messages)
    tools = doctor.check_tools(config)
    assert any(f.status == "warn" and "no-such-viewer-x is not installed" in f.message for f in tools)


def test_worker_errors_dont_close_the_app(tmp_path):
    from dashboard.app import Dashboard
    from dashboard.store import Store

    app = Dashboard(load_config(tmp_path / "config.toml"), Store(":memory:"))
    shown = []

    async def run():
        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            original = app.notify
            app.notify = lambda message, **kw: (shown.append((message, kw)), original(message, **kw))

            async def boom():
                raise ValueError("kaboom")

            worker = app.run_worker(boom(), exit_on_error=False, name="boom")
            for _ in range(100):  # wait_for_complete() would re-raise the worker's error here
                if worker.is_finished:
                    break
                await pilot.pause(0.01)
            await pilot.pause()
            assert app.is_running

    asyncio.run(run())
    assert any("ValueError: kaboom" in message and kw.get("title") == "Something went wrong"
               for message, kw in shown)


def test_report_errors_keep_the_draft(tmp_path, monkeypatch):
    from dashboard import report
    from dashboard.app import Dashboard
    from dashboard.screens import ReportScreen
    from dashboard.store import Store

    config = load_config(tmp_path / "config.toml")
    config.report.dir = str(tmp_path / "reports")

    async def broken(*args, **kwargs):
        raise RuntimeError("bugzilla sent garbage")

    monkeypatch.setattr(report, "generate", broken)
    app = Dashboard(config, Store(":memory:"))

    async def run():
        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("w")
            await pilot.pause()
            await app.screen.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, ReportScreen) and app.is_running
            assert app.screen.editor.text == ""  # the (empty) draft, not "Collecting activity…"
            assert not app.screen.loading

    asyncio.run(run())

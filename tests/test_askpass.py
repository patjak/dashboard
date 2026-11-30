import asyncio
import os
import shutil
import subprocess

import pytest

from dashboard import askpass


@pytest.fixture
def server(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    for key in (askpass.ENV_SOCKET, "SSH_ASKPASS", "GIT_ASKPASS", "SSH_ASKPASS_REQUIRE"):
        monkeypatch.delenv(key, raising=False)
    asked = []
    answers = []

    async def ask(prompt):
        asked.append(prompt)
        return answers.pop(0)

    srv = askpass.AskpassServer(ask)
    return srv, asked, answers


def helper(prompt):
    return subprocess.run([os.environ["SSH_ASKPASS"], prompt], capture_output=True, text=True,
                          start_new_session=True)


def test_round_trip_and_cancel(server):
    srv, asked, answers = server
    answers += ["s3cret pass", None]

    async def run():
        await srv.start()
        assert askpass.active() and askpass.ssh_env() == askpass.ASKPASS_ENV
        assert oct(srv.socket_path.stat().st_mode & 0o777) == "0o600"
        assert oct(srv.socket_path.parent.stat().st_mode & 0o777) == "0o700"
        ok = await asyncio.to_thread(helper, "Enter passphrase for key '/x/id':")
        cancelled = await asyncio.to_thread(helper, "Password:")
        await srv.stop()
        return ok, cancelled

    ok, cancelled = asyncio.run(run())
    assert (ok.returncode, ok.stdout) == (0, "s3cret pass\n")
    assert cancelled.returncode == 1 and cancelled.stdout == ""
    assert asked == ["Enter passphrase for key '/x/id':", "Password:"]
    assert not askpass.active() and askpass.ssh_env() == askpass.BATCH_ENV  # environment restored
    assert not srv.socket_path.exists() and not srv.helper.exists()


def test_helper_without_dashboard_fails(monkeypatch):
    monkeypatch.delenv(askpass.ENV_SOCKET, raising=False)
    with pytest.raises(SystemExit) as exc:
        askpass.helper_main()
    assert exc.value.code == 1


def test_secret_or_not():
    assert askpass.is_secret("Enter passphrase for key '/home/u/.ssh/id_ed25519':")
    assert not askpass.is_secret("Are you sure you want to continue connecting (yes/no/[fingerprint])?")


@pytest.mark.skipif(not shutil.which("ssh-agent") or not shutil.which("ssh-keygen"), reason="needs openssh")
def test_key_loaded_into_own_agent(server, monkeypatch, tmp_path):
    srv, asked, answers = server
    key = tmp_path / "id_test"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "right one", "-C", "test", "-f", str(key)],
                   check=True)
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)  # never the user's own agent
    monkeypatch.delenv("SSH_AGENT_PID", raising=False)
    answers += ["wrong", "right one"]  # ssh-add asks again after a wrong passphrase
    logged = []

    async def run():
        await srv.start()
        try:
            await askpass.ensure_ssh_agent(logged.append, keys=(str(key),))
            listed = subprocess.run(["ssh-add", "-l"], capture_output=True, text=True).stdout
            asked_before = len(asked)
            await askpass.ensure_ssh_agent(logged.append, keys=(str(key),))  # loaded: asks nothing
            return listed, asked_before
        finally:
            pid = askpass._own_agent_pid
            askpass.stop_own_agent()
            await srv.stop()
            assert pid and "SSH_AUTH_SOCK" not in os.environ
            for _ in range(50):
                if not os.path.exists(f"/proc/{pid}") or open(f"/proc/{pid}/stat").read().split()[2] == "Z":
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("own ssh-agent still running")

    listed, asked_before = asyncio.run(run())
    assert "test (ED25519)" in listed
    assert len(asked) == asked_before == 2 and all("passphrase" in p for p in asked)


def test_password_screen():
    from textual.app import App

    from dashboard.screens import PasswordScreen

    app = App()
    results = []

    async def run():
        async with app.run_test() as pilot:
            app.push_screen(PasswordScreen("Password:", why="expired"), results.append)
            await pilot.pause()
            assert app.screen.query_one("#secret").password
            await pilot.press(*"pw1", "enter")
            app.push_screen(PasswordScreen("Password:"), results.append)
            await pilot.pause()
            await pilot.press("x", "escape")
            await pilot.pause()

    asyncio.run(run())
    assert results == ["pw1", None]


def test_dashboard_asks_for_the_obs_password(monkeypatch, tmp_path):
    from dashboard import app as app_mod
    from dashboard.app import Dashboard
    from dashboard.config import load_config
    from dashboard.screens import PasswordScreen
    from dashboard.sources import SourceError
    from dashboard.store import Store

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    calls = {"fetch": 0, "stored": []}

    async def fetch(cfg):
        calls["fetch"] += 1
        if not calls["stored"]:
            raise SourceError(f"OBS: {app_mod.obs.NEEDS_PASSWORD} (stored credentials expired?).")
        return []

    async def store_password(cfg, password):
        calls["stored"].append(password)

    monkeypatch.setattr(app_mod.obs, "fetch", fetch)
    monkeypatch.setattr(app_mod.obs, "store_password", store_password)
    monkeypatch.setitem(app_mod.SOURCES, "obs", ("OBS", fetch))
    cfg = load_config(tmp_path / "config.toml")
    cfg.obs.user = "me"  # a fresh config: only OBS is enabled
    app = Dashboard(cfg, Store(":memory:"), prompts=True)

    async def run():
        async with app.run_test() as pilot:
            for _ in range(100):
                if isinstance(app.screen, PasswordScreen):
                    break
                await pilot.pause(0.02)
            assert isinstance(app.screen, PasswordScreen)
            await pilot.press(*"hunter2", "enter")
            for _ in range(100):
                if calls["fetch"] >= 2:
                    break
                await pilot.pause(0.02)

    asyncio.run(run())
    assert calls["stored"] == ["hunter2"] and calls["fetch"] >= 2

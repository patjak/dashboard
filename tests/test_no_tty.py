"""Child processes must never get the dashboard's terminal (see the osc password prompt bug)."""
import asyncio

import pytest

from dashboard import backport
from dashboard.config import KernelConfig
from dashboard.sources import SourceError, kernel, obs

FAKE_OSC = """#!/bin/sh
# Like osc with expired credentials: ask for a password on the terminal if there is one.
if (exec 3</dev/tty) 2>/dev/null; then echo "READ THE TERMINAL" >&2; exit 1; fi
echo "Password required for user me (apiurl: api.example.org)"
echo "EOFError" >&2
exit 1
"""


@pytest.fixture
def sessions(monkeypatch):
    """Record start_new_session for every async child the dashboard starts."""
    seen = []
    real = asyncio.create_subprocess_exec

    async def spy(*args, **kwargs):
        seen.append(kwargs.get("start_new_session", False))
        return await real(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    return seen


def test_osc_without_terminal_explains_the_password(tmp_path, monkeypatch, sessions):
    (tmp_path / "osc").write_text(FAKE_OSC)
    (tmp_path / "osc").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    with pytest.raises(SourceError) as exc:
        asyncio.run(obs.osc_api("https://api.example.org", "/about"))
    assert "osc needs your password" in str(exc.value) and "osc api /about" in str(exc.value)
    assert sessions == [True]


def test_osc_error_messages():
    assert obs.osc_error(b"", b"HTTP Error 404: Not Found\n", 1) == "OBS: HTTP Error 404: Not Found"
    assert obs.osc_error(b"", b"", 3) == "OBS: osc exited with 3"
    assert "needs your password" in obs.osc_error(b"Password required for user x", b"", 1)


def test_every_child_gets_its_own_session(tmp_path, sessions):
    asyncio.run(backport.run(tmp_path, "true"))
    cfg = KernelConfig(repo=str(tmp_path))
    asyncio.run(kernel.run(cfg, "true"))
    asyncio.run(kernel.succeeds(cfg, "true"))
    assert sessions == [True, True, True]

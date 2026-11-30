"""Passphrases and passwords asked for inside the dashboard.

Background commands have no terminal (so they can't steal the TUI's keys). When ssh
needs a key passphrase, or git a password, it runs ``$SSH_ASKPASS`` / ``$GIT_ASKPASS``
instead. While the dashboard runs, those point at a small helper that asks the
dashboard over a private Unix socket (0600 in a 0700 directory); the dashboard shows
a dialog and sends the answer back. Answers are never logged or written to disk.

So that the passphrase is needed only once per session, ``ensure_ssh_agent`` makes
sure an ssh-agent holds the keys before fetching (starting one if there is none; it
is stopped again when the dashboard exits).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import socket
import sys
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path

ENV_SOCKET = "DASHBOARD_ASKPASS_SOCKET"
# Batch mode when nobody can answer: fail instead of waiting for a prompt.
BATCH_ENV = {"GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=20", "GIT_TERMINAL_PROMPT": "0"}
# With the dashboard answering: no batch mode (it disables askpass), prompts come to us.
ASKPASS_ENV = {"GIT_SSH_COMMAND": "ssh -o ConnectTimeout=20", "GIT_TERMINAL_PROMPT": "0"}


def active() -> bool:
    return bool(os.environ.get(ENV_SOCKET))


def ssh_env() -> dict[str, str]:
    """Environment for git/ssh commands, depending on whether the dashboard can answer prompts."""
    return dict(ASKPASS_ENV if active() else BATCH_ENV)


def is_secret(prompt: str) -> bool:
    """Passphrases and passwords are hidden; yes/no questions (host keys) are not."""
    return not re.search(r"\(yes/no", prompt)


def _runtime_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    path = Path(base) / f"dashboard-{os.getuid()}"
    path.mkdir(mode=0o700, exist_ok=True)
    path.chmod(0o700)
    return path


class AskpassServer:
    """Answers askpass helpers through ``ask(prompt) -> answer or None`` (None: cancelled)."""

    def __init__(self, ask: Callable[[str], Awaitable[str | None]]):
        self.ask = ask
        self.server: asyncio.AbstractServer | None = None
        self.socket_path: Path | None = None
        self.helper: Path | None = None
        self._lock = asyncio.Lock()  # one dialog at a time
        self._saved_env: dict[str, str | None] = {}

    async def start(self) -> None:
        directory = _runtime_dir()
        self.socket_path = directory / f"askpass-{os.getpid()}.sock"
        self.socket_path.unlink(missing_ok=True)
        old_umask = os.umask(0o177)
        try:
            self.server = await asyncio.start_unix_server(self._handle, path=str(self.socket_path))
        finally:
            os.umask(old_umask)
        self.socket_path.chmod(0o600)
        self.helper = directory / f"askpass-{os.getpid()}"
        package_root = Path(__file__).resolve().parent.parent
        self.helper.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(package_root)!r})\n"
                               "from dashboard.askpass import helper_main\nhelper_main()\n")
        self.helper.chmod(0o700)
        env = {ENV_SOCKET: str(self.socket_path), "SSH_ASKPASS": str(self.helper),
               "SSH_ASKPASS_REQUIRE": "force", "GIT_ASKPASS": str(self.helper)}
        for key, value in env.items():
            self._saved_env[key] = os.environ.get(key)
            os.environ[key] = value

    async def stop(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        for path in (self.socket_path, self.helper):
            if path:
                path.unlink(missing_ok=True)
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._saved_env = {}

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = json.loads((await reader.readline()).decode() or "{}")
            prompt = str(request.get("prompt", "")).strip() or "Password:"
            async with self._lock:
                answer = await self.ask(prompt)
            writer.write((json.dumps({"answer": answer}) + "\n").encode())
            await writer.drain()
        except (ValueError, ConnectionError):
            pass
        finally:
            writer.close()


def helper_main() -> None:
    """The askpass program ssh/git run: ask the dashboard, print the answer, exit 1 if cancelled."""
    prompt = sys.argv[1] if len(sys.argv) > 1 else "Password:"
    path = os.environ.get(ENV_SOCKET)
    if not path:
        sys.exit(1)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.connect(path)
            conn.sendall((json.dumps({"prompt": prompt}) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
        answer = json.loads(data.decode() or "{}").get("answer")
    except (OSError, ValueError):
        sys.exit(1)
    if answer is None:
        sys.exit(1)
    sys.stdout.write(answer + "\n")


# ssh-agent: ask for a key's passphrase once per session

_own_agent_pid: int | None = None


async def _run(*args: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, env={**os.environ, **ssh_env()}, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, start_new_session=True)
    out, _ = await proc.communicate()
    return proc.returncode, out.decode(errors="replace")


async def ensure_ssh_agent(log: Callable[[str], None] = lambda text: None, keys: tuple[str, ...] = ()) -> None:
    """Make sure an ssh-agent holds the default keys, asking for passphrases (via askpass) once.

    Does nothing when nobody can answer prompts, or when the agent already has keys.
    """
    global _own_agent_pid
    if not active():
        return
    code, _ = await _run("ssh-add", "-l") if os.environ.get("SSH_AUTH_SOCK") else (2, "")
    if code == 0:
        return  # keys loaded
    if code == 2:  # no agent to talk to: start our own for this session
        code, out = await _run("ssh-agent", "-s")
        sock = re.search(r"SSH_AUTH_SOCK=([^;]+);", out)
        pid = re.search(r"SSH_AGENT_PID=(\d+);", out)
        if code != 0 or not sock or not pid:
            log(f"couldn't start an ssh-agent: {out.strip()}")
            return
        os.environ["SSH_AUTH_SOCK"], os.environ["SSH_AGENT_PID"] = sock.group(1), pid.group(1)
        _own_agent_pid = int(pid.group(1))
    log("loading your ssh key into the agent (you'll be asked for its passphrase)…")
    code, out = await _run("ssh-add", *keys)  # no keys: the default ones (~/.ssh/id_*)
    if code != 0:
        log(f"ssh-add didn't load a key: {out.strip().splitlines()[-1] if out.strip() else code}")


def stop_own_agent() -> None:
    """Stop the ssh-agent ensure_ssh_agent started, if any."""
    global _own_agent_pid
    if _own_agent_pid:
        try:
            os.kill(_own_agent_pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        for key in ("SSH_AUTH_SOCK", "SSH_AGENT_PID"):
            os.environ.pop(key, None)
        _own_agent_pid = None

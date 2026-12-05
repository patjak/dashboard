"""`dashboard doctor`: is everything the dashboard depends on in working order?

Each check returns findings (ok / warn / fail) with what to do about it. The quick set
runs in the background at startup; the full set (with logins to the services) runs on
`D` in the TUI and with `dashboard doctor`.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import socket
import time
from dataclasses import dataclass
from pathlib import Path

from dashboard import askpass, settings
from dashboard.backport import scratch_root
from dashboard.config import Config
from dashboard.sources import kill_tree

SYMBOLS = {"ok": "✓", "warn": "!", "fail": "✗"}
CHECK_TIMEOUT = 30  # seconds per check
MIN_SCRATCH_GIB = 4  # an expanded tree, the vanilla tree and a build directory
MIN_WORKTREE_GIB = 2


@dataclass
class Finding:
    area: str
    status: str  # ok, warn, fail
    message: str


async def _run(*args: str, cwd: Path | None = None, timeout: float = 20) -> tuple[int, str]:
    """A command without a terminal (like everything the dashboard runs); (code, stdout+stderr)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=cwd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, start_new_session=True)
    except OSError as exc:
        return 127, str(exc)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        kill_tree(proc)
        if isinstance(exc, asyncio.CancelledError):
            raise
        return 124, "timed out"
    return proc.returncode, out.decode(errors="replace")


def _free_gib(path: Path) -> float | None:
    while not path.exists() and path != path.parent:
        path = path.parent
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    return st.f_bavail * st.f_frsize / 2**30


# The checks; each returns a list of findings

def check_config(config: Config) -> list[Finding]:
    if not config.problems:
        return [Finding("config", "ok", f"{config.path} is fine")]
    return [Finding("config", "fail", p) for p in config.problems]


async def check_service(name: str, label: str, config: Config) -> list[Finding]:
    values = settings.form_values(config.path)[name]
    # Values that come from elsewhere (bugzillarc, $JIRA_TOKEN, oscrc) are in the loaded config.
    for key, value in vars(getattr(config, name)).items():
        if key in values and not values[key]:
            values[key] = value
    try:
        message = await asyncio.wait_for(settings.TESTS[name](values), CHECK_TIMEOUT)
    except settings.TestFailed as exc:
        return [Finding(label, "fail", str(exc))]
    except Exception as exc:  # network errors and the like
        return [Finding(label, "fail", f"{type(exc).__name__}: {exc}")]
    return [Finding(label, "ok", message)]


async def check_osc_login(config: Config) -> list[Finding]:
    """Do osc's stored credentials still work? (They expire with the keyring backend.)"""
    if not shutil.which("osc"):
        return [Finding("OBS", "warn", "osc is not installed; the OBS tab stays empty")]
    code, out = await _run("osc", "-A", config.obs.apiurl, "api", "/about")
    if code == 0:
        return [Finding("OBS", "ok", f"osc can log in to {config.obs.apiurl}")]
    if "Password required" in out or "EOFError" in out:
        return [Finding("OBS", "fail", "osc's stored credentials expired; run `osc api /about` in a terminal")]
    return [Finding("OBS", "fail", f"osc api /about failed: {out.strip().splitlines()[-1] if out.strip() else code}")]


def _ssh_host(url: str) -> str:
    """The host of an ssh/https git remote: user@host:path, ssh://user@host/path, https://host/path."""
    if m := re.match(r"^[a-z+]+://(?:[^@/]+@)?([^:/]+)", url):
        return m.group(1)
    if m := re.match(r"^(?:[^@]+@)?([^:/]+):", url):
        return m.group(1)
    return ""


async def check_kernel(config: Config) -> list[Finding]:
    k = config.kernel
    out: list[Finding] = []
    if not (k.path / ".git").exists():
        return [Finding("CVEs", "warn", f"{k.path} is not a kernel-source checkout; CVE tracking and "
                                        "backports are off (set it with S → CVEs)")]
    out.append(Finding("CVEs", "ok" if k.user else "fail",
                       f"kernel-source at {k.path}, user {k.user}" if k.user
                       else "no user for users/<user>/…/for-next (set it with S → CVEs)"))

    code, url = await _run("git", "remote", "get-url", "origin", cwd=k.path)
    host = _ssh_host(url.strip()) if code == 0 else ""
    if host:
        try:
            await asyncio.wait_for(asyncio.to_thread(socket.getaddrinfo, host, 22), 10)
            out.append(Finding("network", "ok", f"{host} resolves"))
        except (OSError, asyncio.TimeoutError):
            out.append(Finding("network", "fail", f"{host} doesn't resolve: is the VPN up? (git fetch will fail)"))
        if not url.startswith(("http://", "https://")):
            out += await check_ssh()

    if not (k.path / "scripts" / "check-kernel-fix").exists():
        out.append(Finding("CVEs", "fail", "scripts/check-kernel-fix is missing in kernel-source"))
    db = k.path / ".git" / "alt-commits.db"
    if not (k.path / "scripts" / "alt-commits" / "alt-lookup").exists():
        out.append(Finding("backport", "warn", "scripts/alt-commits/alt-lookup is missing; only "
                                               "\"(cherry picked from …)\" lines find siblings"))
    elif not db.exists():
        out.append(Finding("backport", "ok" if k.alt_scan else "warn",
                           "alt-lookup has no database yet" + (" (it builds one on first use, ~30 s)"
                                                               if k.alt_scan else "; run alt-scan once")))
    elif time.time() - db.stat().st_mtime > 7 * 86400 and not k.alt_scan:
        out.append(Finding("backport", "warn", "alt-lookup's database is over a week old; run alt-scan"))

    linux = k.linux_path
    if not str(linux) or not ((linux / ".git").exists() or (linux / "HEAD").exists()):
        out.append(Finding("backport", "fail", f"no upstream Linux clone at {linux or '(unset)'}: set "
                                               "$LINUX_GIT or S → CVEs → Upstream Linux clone"))
    else:
        version = ""
        config_sh = k.path / "rpm" / "config.sh"
        if config_sh.exists() and (m := re.search(r"^SRCVERSION=(\S+)", config_sh.read_text(), re.M)):
            version = m.group(1)
        if version:
            code, _ = await _run("git", "rev-parse", "--verify", "--quiet", f"refs/tags/v{version}", cwd=linux)
            out.append(Finding("backport", "ok" if code == 0 else "fail",
                               f"upstream clone {linux} has v{version}" if code == 0 else
                               f"upstream clone {linux} lacks tag v{version}; fetch its tags"))
    return out


async def check_ssh() -> list[Finding]:
    """Can ssh use a key? In the TUI the dashboard asks for passphrases; elsewhere it can't."""
    code, _ = await _run("ssh-add", "-l") if shutil.which("ssh-add") else (2, "")
    if code == 0:
        return [Finding("ssh", "ok", "ssh-agent has keys")]
    keys = [p for p in (Path.home() / ".ssh").glob("id_*") if p.suffix != ".pub" and p.is_file()]
    locked = []
    for key in keys:
        c, _ = await _run("ssh-keygen", "-y", "-P", "", "-f", str(key))
        if c != 0:
            locked.append(key.name)
    if locked and len(locked) == len(keys) and askpass.active():
        return [Finding("ssh", "ok", f"{', '.join(locked)} needs a passphrase; the dashboard asks for it "
                                     "once, at the first git fetch")]
    if locked and len(locked) == len(keys):
        why = "no ssh-agent is running" if code == 2 else "the ssh-agent has no keys"
        needs = "needs" if len(locked) == 1 else "need"
        return [Finding("ssh", "fail", f"{why} and {', '.join(locked)} {needs} a passphrase: git fetch will fail. "
                                       "Start one first (eval $(ssh-agent); ssh-add), or use the TUI, which asks for it")]
    return [Finding("ssh", "ok", "an ssh key without passphrase is available")]


def check_tools(config: Config) -> list[Finding]:
    k = config.kernel
    if not (k.path / ".git").exists():
        return []
    wanted = [("patch", "fail", "apply checks"), ("make", "fail", "compile checks"),
              ("gcc", "fail", "compile checks"), ("quilt", "warn", "sequence-patch")]
    if k.rapid:
        wanted.append(("rapidquilt", "warn", "fast apply checks (falls back to --fast)"))
    viewer = (k.viewer or "").split()
    if viewer:
        wanted.append((viewer[0], "warn", "showing patches (falls back to a built-in viewer)"))
    diff_viewer = (k.diff_viewer or "").split()
    if diff_viewer:
        wanted.append((diff_viewer[0], "warn", "side-by-side review (falls back to a built-in view)"))
    if k.gitfix_branches:
        wanted.append(("git-fixes", "warn", "the Git-fixes tab"))
    if config.github.enabled:
        wanted.append(("gh", "fail", "the GitHub tab"))
    missing = [(tool, level, use) for tool, level, use in wanted if not shutil.which(tool)]
    if not missing:
        return [Finding("tools", "ok", "all found: " + ", ".join(t for t, _, _ in wanted))]
    return [Finding("tools", level, f"{tool} is not installed (needed for {use})") for tool, level, use in missing]


def check_space(config: Config) -> list[Finding]:
    k = config.kernel
    if not (k.path / ".git").exists():
        return []
    out = []
    scratch = scratch_root(k)
    free = _free_gib(scratch)
    used = sum(f.stat().st_size for f in scratch.rglob("*") if f.is_file()) / 2**30 if scratch.exists() else 0
    if free is not None:
        out.append(Finding("space", "ok" if free >= MIN_SCRATCH_GIB else "warn",
                           f"{scratch}: {free:.1f} GiB free, {used:.1f} GiB used by expanded trees"
                           + ("" if free >= MIN_SCRATCH_GIB else f" (a backport needs ~{MIN_SCRATCH_GIB} GiB)")))
    worktrees = Path(k.worktree_dir).expanduser()
    free = _free_gib(worktrees)
    if free is not None and free < MIN_WORKTREE_GIB:
        out.append(Finding("space", "warn", f"{worktrees}: only {free:.1f} GiB free (a worktree needs ~0.5 GiB)"))
    return out


async def run_checks(config: Config, full: bool = True) -> list[Finding]:
    """All checks; ``full`` adds the service logins (Bugzilla, Jira, Ollama), which take longer."""
    findings = check_config(config)
    tasks = [check_osc_login(config) if config.obs.enabled else _none("OBS", "off (no user)"),
             check_kernel(config)]
    if full:
        tasks.append(check_service("bugzilla", "Bugzilla", config) if config.bugzilla.enabled
                     else _none("Bugzilla", "off (no email or API key)"))
        tasks.append(check_service("jira", "Jira", config) if config.jira.enabled
                     else _none("Jira", "off (no token)"))
    if full and config.github.enabled:
        tasks.append(check_service("github", "GitHub", config))
    if config.ollama.model:
        tasks.append(check_service("ollama", "Ollama", config))
    if config.mail.enabled:
        tasks.append(check_mail(config))
    for result in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(result, BaseException):
            findings.append(Finding("doctor", "fail", f"a check crashed: {type(result).__name__}: {result}"))
        else:
            findings += result
    return findings + check_tools(config) + check_space(config)


async def check_mail(config: Config) -> list[Finding]:
    """Can the report be mailed? msmtp --pretend only: no connection, nothing sent."""
    from dashboard import mail
    from dashboard.sources import SourceError

    try:
        frm = await mail.sender(config.mail)
    except SourceError as exc:
        return [Finding("mail", "warn", f"{exc} (mailing the report won't work)")]
    return [Finding("mail", "ok", f"msmtp account {config.mail.account or 'default'} sends as {frm}; "
                                  "Settings > Mail > Test checks the server")]


async def _none(area: str, message: str) -> list[Finding]:
    return [Finding(area, "ok", message)]


def log_findings(findings: list[Finding]) -> None:
    from dashboard.logs import log

    for f in findings:
        if f.status != "ok":
            log.warning("doctor: %s %s: %s", f.status, f.area, f.message)


def render(findings: list[Finding]) -> str:
    width = max((len(f.area) for f in findings), default=8)
    lines = [f"{SYMBOLS[f.status]} {f.area:<{width}}  {f.message}" for f in findings]
    fails = sum(f.status == "fail" for f in findings)
    warns = sum(f.status == "warn" for f in findings)
    summary = "Everything looks fine." if not fails and not warns else \
        f"{fails} problem{'s' * (fails != 1)}, {warns} warning{'s' * (warns != 1)}."
    return "\n".join(lines + ["", summary])

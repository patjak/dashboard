"""Configuration loading.

The config file lives at ``$XDG_CONFIG_HOME/dashboard/config.toml``. Missing
values fall back to existing tool configs where possible: the Bugzilla API key
from ``~/.bugzillarc`` (python-bugzilla format) and the OBS user from osc's
``oscrc``. Secrets may also come from the environment (``BUGZILLA_API_KEY``,
``JIRA_TOKEN``).
"""

from __future__ import annotations

import configparser
import os
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import get_origin, get_type_hints
from urllib.parse import urlparse


def _xdg(var: str, default: str) -> Path:
    return Path(os.environ.get(var) or Path.home() / default)


CONFIG_PATH = _xdg("XDG_CONFIG_HOME", ".config") / "dashboard" / "config.toml"
DATA_DIR = _xdg("XDG_DATA_HOME", ".local/share") / "dashboard"
STATE_DIR = _xdg("XDG_STATE_HOME", ".local/state") / "dashboard"

SAMPLE_CONFIG = """\
# Dashboard configuration. Remove a section's credentials to disable it.

[bugzilla]
# REST endpoint. SUSE's API host accepts API keys; bugzilla.suse.com itself is behind SSO.
url = "https://apibugzilla.suse.com"
web_url = "https://bugzilla.suse.com"
email = ""
# api_key = ""          # defaults to the key in ~/.bugzillarc or $BUGZILLA_API_KEY
include_needinfo = true  # also show bugs with a needinfo request for me

[jira]
url = "https://jira.suse.com"
# Personal access token: Jira > Profile > Personal Access Tokens. Or set $JIRA_TOKEN.
token = ""
jql = "assignee = currentUser() AND resolution = Unresolved ORDER BY updated DESC"

[obs]
apiurl = "https://api.opensuse.org"
web_url = "https://build.opensuse.org"
# user = ""             # defaults to the user in oscrc
# Projects whose packages should all be included (in addition to packages
# where you are listed as maintainer directly).
projects = []
check_builds = true
home = true              # home:<user> and its subprojects too (packages synced from git: their commits)
home_packages = []       # only these of them, e.g. ["home:me:tools/foo", "home:me:rocm/*"]; empty: all

[github]
# Through the gh CLI: log in once per account with `gh auth login`.
accounts = []            # GitHub logins, e.g. ["octocat"]
notifications = true     # list unread notifications too
# Repositories whose work goes into the weekly report: "owner/name", or "owner/*"
# for all of an owner's. Everything else is only shown in the GitHub tab.
report_repos = []

[git]
# Local git repositories (the Git tab, and my commits in them for the report).
repos = []               # paths, e.g. ["~/src/dashboard", "~/work/tool"]
emails = []              # more author emails of mine; each repo's user.email is always used

[kernel]
# CVE backport tracking in a kernel-source checkout. For each CVE in a bug
# assigned to me: "local" once it is in my local <branch>-for-next (backported,
# not pushed yet), "pushed" once it is in origin/users/<user>/<branch>/for-next,
# "merged" once origin/<branch> has it, "needed" where scripts/check-kernel-fix
# says a backport is still required.
repo = "~/suse/kernel/kernel-source"
# user = ""             # defaults to the local part of the repo's git user.email
fetch = true             # git fetch origin before each check
check_script = true      # run scripts/check-kernel-fix per CVE (slow; cached)
refresh_hours = 6        # rerun check-kernel-fix for a CVE after this long
watch_refresh_hours = 24 # the same for CVEs that were mine once (handed back or reassigned)
# Git-fixes tab: upstream fixes for patches I backported to these branches.
gitfix_branches = ["SL-16.1", "SL-16.0"]
gitfix_hours = 24        # check again after this long
gitfix_fetch = true      # git fetch in the upstream clone first (remote refs only)
# Backporting (b in the CVEs tab, B anywhere, or `dashboard backport`). Never pushes.
# linux_git = ""        # upstream Linux clone; defaults to $LINUX_GIT
branch_suffix = "-for-next"  # commits go to the local branch <branch><suffix> (like origin's for-next)
# worktree_dir = "~/.local/share/dashboard/worktrees"   # one git worktree per branch
scratch_dir = "/dev/shm/{user}"   # expanded kernel trees for apply checks; {user} = user above
rapid = true             # sequence-patch --rapid (rapidquilt); --fast with patch(1) otherwise
# signature = ""        # Acked-by line; defaults to the repo's git user.name <user.email>
compile = true           # build the touched .c files of each backport (seconds after the first)
viewer = "tig"           # how patches are shown (piped in, like `tig < patch`); empty: built-in
diff_viewer = "nvim -R -O {left} {right}"   # side-by-side comparison of an AI suggestion; empty: built-in
# editor = ""           # for "edit by hand" ({file} = the patch); empty: $VISUAL, $EDITOR, nvim, vim, vi
alt_scan = true          # let alt-lookup build/refresh its database (weekly; a full scan is ~30 s)

[mail]
# Sending the weekly report with msmtp (ctrl+e in the report screen, or
# `dashboard report --mail test|list|ADDRESS`). Nothing is sent without asking.
# account = ""          # msmtp account; empty: msmtp's default
# sender = ""           # From; empty: the account's from address
to = ""                  # the list, e.g. suse-labs@suse.de
test_to = ""             # an address of your own for trying it out
cc = []
subject = "{first_line}" # the report's header line

[ollama]
# Let a local model write the item descriptions of the weekly report
# (ctrl+g in the report screen, or `dashboard report --ai`).
url = "http://localhost:11434"
fallback_urls = []       # more servers, tried in order when the one above can't be reached or lacks the model
model = ""               # e.g. "qwen3.8:27b"; empty disables AI writing
temperature = 0.2
timeout = 300            # seconds per item
num_ctx = 0              # context window; 0 = the model's maximum (one value avoids reloads)
# Backport assistant: helps adapt patches that don't apply (in the backport flow).
# backport_model = ""   # defaults to model; a code model may do better
backport_think = "low"   # off, low, medium, high
backport_timeout = 1800  # seconds per model reply
tool_budget = 25         # code lookups per attempt
attempts = 3             # tries per patch
compile_check = true     # build the touched files before offering the result

[report]
# Weekly report (SUSE Labs format).
name = ""                # e.g. your login, used in the header
# Placeholders: {name} {weeks} ("week 48" or "weeks 46-48") {week} {year} {start} {end}
header = "work report - {name} - {weeks}"
# Where report .txt files are saved.
# dir = "~/.local/share/dashboard/reports"
width = 74               # wrap lines for plain-text email
"""


@dataclass
class BugzillaConfig:
    url: str = "https://apibugzilla.suse.com"
    web_url: str = "https://bugzilla.suse.com"
    email: str = ""
    api_key: str = ""
    include_needinfo: bool = True

    @property
    def enabled(self) -> bool:
        return bool(self.email and self.api_key)


@dataclass
class JiraConfig:
    url: str = "https://jira.suse.com"
    token: str = ""
    jql: str = "assignee = currentUser() AND resolution = Unresolved ORDER BY updated DESC"

    @property
    def enabled(self) -> bool:
        return bool(self.token)


@dataclass
class ObsConfig:
    apiurl: str = "https://api.opensuse.org"
    web_url: str = "https://build.opensuse.org"
    user: str = ""
    projects: list[str] = field(default_factory=list)
    check_builds: bool = True
    home: bool = True  # home:<user> and its subprojects: their packages, and my work in them for the report
    home_packages: list[str] = field(default_factory=list)  # project/package (or patterns) to track; empty: all

    @property
    def enabled(self) -> bool:
        return bool(self.user)


@dataclass
class GitHubConfig:
    accounts: list[str] = field(default_factory=list)  # GitHub logins, each logged in to gh
    notifications: bool = True  # list unread notifications in the tab
    report_repos: list[str] = field(default_factory=list)  # owner/name or owner/*: their work goes into the report

    @property
    def enabled(self) -> bool:
        return bool(self.accounts)


@dataclass
class GitConfig:
    repos: list[str] = field(default_factory=list)  # paths of local git repositories
    emails: list[str] = field(default_factory=list)  # author emails besides each repo's user.email

    @property
    def enabled(self) -> bool:
        return bool(self.repos)


@dataclass
class KernelConfig:
    repo: str = "~/suse/kernel/kernel-source"
    user: str = ""
    fetch: bool = True
    check_script: bool = True
    refresh_hours: float = 6
    watch_refresh_hours: float = 24  # CVEs that are no longer mine are still watched, less often
    # Git-fixes tab
    gitfix_branches: list[str] = field(default_factory=lambda: ["SL-16.1", "SL-16.0"])
    gitfix_hours: float = 24
    gitfix_fetch: bool = True  # git fetch in the upstream clone first (remote refs only)
    # Backporting
    linux_git: str = ""  # upstream Linux clone; default $LINUX_GIT
    branch_suffix: str = "-for-next"  # local work branch: <branch><suffix>
    worktree_dir: str = str(DATA_DIR / "worktrees")
    scratch_dir: str = "/dev/shm/{user}"  # expanded trees for apply checks; {user}: the user above
    rapid: bool = True  # sequence-patch --rapid when rapidquilt is installed
    signature: str = ""  # Acked-by; default "git user.name <user.email>" of the repo
    compile: bool = True  # build the touched objects of every backport that applies
    viewer: str = "tig"  # shows patches (text on stdin); empty: the built-in viewer
    editor: str = ""  # "edit by hand"; empty: $VISUAL, $EDITOR, nvim, vim, vi
    diff_viewer: str = "nvim -R -O {left} {right}"  # side by side, as they are; empty: a built-in two-column view
    alt_scan: bool = True  # let scripts/alt-commits/alt-lookup build/update its database (a full scan is ~30 s)

    @property
    def path(self) -> Path:
        return Path(self.repo).expanduser()

    @property
    def linux_path(self) -> Path:
        return Path(self.linux_git or os.environ.get("LINUX_GIT", "")).expanduser()

    @property
    def enabled(self) -> bool:
        return bool(self.user) and (self.path / ".git").exists()


@dataclass
class OllamaConfig:
    url: str = "http://localhost:11434"
    fallback_urls: list[str] = field(default_factory=list)  # tried in order when url can't be used
    model: str = ""
    temperature: float = 0.2
    timeout: float = 300
    # Context window for every request. 0 = the model's maximum. One value for
    # all uses on purpose: Ollama reloads the model when num_ctx changes.
    num_ctx: int = 0
    # Backport assistant (helps with patches that don't apply)
    backport_model: str = ""  # empty: model
    backport_think: str = "low"  # off, low, medium, high/xhigh: reasoning before answering
    backport_timeout: float = 1800  # seconds per model reply; long prompts are slow on CPU/iGPU
    tool_budget: int = 25  # lookups the model may do per attempt
    attempts: int = 3  # tries per patch, each fed the previous failure
    compile_check: bool = True  # build the touched objects before offering the result

    @property
    def urls(self) -> list[str]:
        """The server, then the fallbacks (each once)."""
        return list(dict.fromkeys(u.strip().rstrip("/") for u in [self.url, *self.fallback_urls] if u.strip()))

    @property
    def assistant_model(self) -> str:
        return self.backport_model or self.model

    @property
    def enabled(self) -> bool:
        return bool(self.model)


@dataclass
class ReportConfig:
    name: str = ""
    header: str = "work report - {name} - {weeks}"
    dir: str = str(DATA_DIR / "reports")
    width: int = 74

    @property
    def path(self) -> Path:
        return Path(self.dir).expanduser()


@dataclass
class MailConfig:
    account: str = ""  # msmtp account (msmtp -a); empty: msmtp's default account
    sender: str = ""  # the From address; empty: the account's "from" in the msmtp config
    to: str = ""  # where the report goes, e.g. the SUSE Labs list
    test_to: str = ""  # an address of your own for trying it out
    cc: list[str] = field(default_factory=list)  # also on sends to the list
    subject: str = "{first_line}"  # {first_line}: the report's header line

    @property
    def enabled(self) -> bool:
        return bool(self.to or self.test_to)


@dataclass
class Config:
    bugzilla: BugzillaConfig
    jira: JiraConfig
    obs: ObsConfig
    report: ReportConfig = field(default_factory=ReportConfig)
    ollama: OllamaConfig = field(default_factory=OllamaConfig)
    kernel: KernelConfig = field(default_factory=KernelConfig)
    mail: MailConfig = field(default_factory=MailConfig)
    github: GitHubConfig = field(default_factory=GitHubConfig)
    git: GitConfig = field(default_factory=GitConfig)
    path: Path = CONFIG_PATH
    problems: list[str] = field(default_factory=list)  # what was wrong in the file; defaults were used


def _bugzillarc_key(url: str) -> str:
    """Look up an API key for ``url`` in python-bugzilla's rc files."""
    host = urlparse(url).hostname or ""
    parser = configparser.ConfigParser()
    parser.read([Path.home() / ".bugzillarc", Path.home() / ".config/python-bugzilla/bugzillarc"])
    for section in parser.sections():
        if section in (host, url) or urlparse(section).hostname == host:
            return parser[section].get("api_key", "")
    return ""


def _oscrc_user(apiurl: str) -> str:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read([Path.home() / ".config/osc/oscrc", Path.home() / ".oscrc"])
    for section in (apiurl, apiurl.rstrip("/") + "/"):
        if parser.has_section(section):
            return parser[section].get("user", "")
    return ""


def _git_user(repo: Path) -> str:
    """"pjakobsson" from user.email pjakobsson@suse.de in the repo's git config."""
    try:
        email = subprocess.run(
            ["git", "-C", str(repo), "config", "user.email"], capture_output=True, text=True, timeout=10,
            start_new_session=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    return email.partition("@")[0]


def _valid(value, hint) -> tuple[bool, object]:
    """Whether ``value`` fits the declared type; ints are fine where floats are expected."""
    origin = get_origin(hint) or hint
    if origin is bool:
        return isinstance(value, bool), value
    if origin is float:
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        return ok, float(value) if ok else value
    if origin is int:
        return isinstance(value, int) and not isinstance(value, bool), value
    if origin is list:
        return isinstance(value, list) and all(isinstance(v, str) for v in value), value
    return isinstance(value, str), value


TYPE_NAMES = {bool: "true or false", int: "a whole number", float: "a number", list: "a list of strings",
              str: "a string"}


def _section(data: dict, cls, name: str, problems: list[str] | None = None):
    """Build a config section; values of the wrong type fall back to the default (and are reported)."""
    table = data.get(name, {})
    if not isinstance(table, dict):
        if problems is not None:
            problems.append(f"[{name}] must be a table; using the defaults")
        return cls()
    hints = get_type_hints(cls)
    known = {}
    for key, value in table.items():
        if key not in cls.__dataclass_fields__:
            continue  # unknown keys are kept in the file but ignored here
        ok, value = _valid(value, hints[key])
        if ok:
            known[key] = value
        elif problems is not None:
            expected = TYPE_NAMES.get(get_origin(hints[key]) or hints[key], "something else")
            problems.append(f"[{name}] {key} = {value!r}: expected {expected}; using the default")
    return cls(**known)


def load_config(path: Path = CONFIG_PATH) -> Config:
    """Load the config, writing a commented sample on first run."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(SAMPLE_CONFIG)
    problems: list[str] = []
    try:
        data = tomllib.loads(path.read_text())
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        problems.append(f"{path} can't be read ({exc}); using the defaults. Fix it with S or an editor.")
        data = {}

    bz = _section(data, BugzillaConfig, "bugzilla", problems)
    bz.api_key = bz.api_key or os.environ.get("BUGZILLA_API_KEY", "") or _bugzillarc_key(bz.url)

    jira = _section(data, JiraConfig, "jira", problems)
    jira.token = jira.token or os.environ.get("JIRA_TOKEN", "")

    obs = _section(data, ObsConfig, "obs", problems)
    obs.user = obs.user or _oscrc_user(obs.apiurl)

    report = _section(data, ReportConfig, "report", problems)
    ollama = _section(data, OllamaConfig, "ollama", problems)

    kernel = _section(data, KernelConfig, "kernel", problems)
    mail = _section(data, MailConfig, "mail", problems)
    github = _section(data, GitHubConfig, "github", problems)
    git = _section(data, GitConfig, "git", problems)
    if not kernel.user and (kernel.path / ".git").exists():
        kernel.user = _git_user(kernel.path)

    return Config(bugzilla=bz, jira=jira, obs=obs, report=report, ollama=ollama, kernel=kernel, mail=mail, github=github, git=git,
                  path=path, problems=problems)

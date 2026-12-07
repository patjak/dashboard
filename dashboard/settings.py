"""What the settings screen edits, writing config.toml, and connection tests.

Only values that differ from the defaults are written, so defaults can
improve later. Keys and sections the form doesn't know are kept.
"""

from __future__ import annotations

import asyncio
import getpass
import json
import os
import shutil
import tomllib
from dataclasses import MISSING, dataclass, fields
from pathlib import Path
from typing import get_origin, get_type_hints

import httpx

from dashboard.config import (
    BugzillaConfig, GitConfig, GitHubConfig, JiraConfig, KernelConfig, MailConfig, ObsConfig, OllamaConfig, ReportConfig,
    _bugzillarc_key, _git_user, _oscrc_user,
)


@dataclass(frozen=True)
class Setting:
    key: str
    label: str
    help: str = ""
    secret: bool = False


@dataclass(frozen=True)
class Section:
    name: str  # TOML table and Config attribute
    title: str
    cls: type
    settings: tuple[Setting, ...]
    help: str = ""


SECTIONS = (
    Section("bugzilla", "Bugzilla", BugzillaConfig, (
        Setting("email", "Email", "Your Bugzilla login, e.g. first.last@suse.com"),
        Setting("api_key", "API key", "Bugzilla > Preferences > API Keys. Leave empty to use ~/.bugzillarc "
                "or $BUGZILLA_API_KEY.", secret=True),
        Setting("url", "REST URL", "apibugzilla.suse.com accepts API keys; bugzilla.suse.com is behind SSO"),
        Setting("web_url", "Web URL", "Used for links"),
        Setting("include_needinfo", "Include needinfo", "Also list bugs with a needinfo request for you"),
    )),
    Section("jira", "Jira", JiraConfig, (
        Setting("token", "Personal access token", "Jira > Profile > Personal Access Tokens. Leave empty to "
                "use $JIRA_TOKEN.", secret=True),
        Setting("url", "URL"),
        Setting("jql", "JQL", "Which issues the Jira tab lists"),
    )),
    Section("obs", "OBS", ObsConfig, (
        Setting("user", "User", "Leave empty to use the user from osc's oscrc"),
        Setting("apiurl", "API URL"),
        Setting("web_url", "Web URL", "Used for links"),
        Setting("projects", "Extra projects", "Comma-separated; every package in these projects is included"),
        Setting("check_builds", "Check builds", "Show build results per package"),
        Setting("home", "My home projects", "home:<user> and all its subprojects: their packages in the tab, and "
                "the work in them in the report (for packages synced from git, e.g. src.opensuse.org, the git "
                "commits)"),
        Setting("home_packages", "Home packages to track", "Comma separated project/package (or patterns like "
                "home:me:rocm/*); empty: all of them. 'Choose packages…' lists them to tick."),
    ), help="OBS is reached through osc, so osc must already be logged in."),
    Section("github", "GitHub", GitHubConfig, (
        Setting("accounts", "Accounts", "Comma separated GitHub logins. Log in to each once with `gh auth login` "
                "(gh keeps several accounts)."),
        Setting("notifications", "Notifications", "List your unread notifications in the GitHub tab too"),
        Setting("report_repos", "Repos in the work report", "Comma separated: owner/name, or owner/* for all of an "
                "owner's repos. Work elsewhere is only shown in the tab. 'Choose repos…' lists yours to tick; R on the GitHub tab adds or "
                "removes one."),
    ), help="Uses gh's stored logins. Private repositories are left out. Test checks each account's login."),
    Section("git", "Git repos", GitConfig, (
        Setting("repos", "Repositories", "Comma separated paths of local git repositories, e.g. ~/src/tool, "
                "~/work/project. 'Add repository…' lets you pick one in a directory tree."),
        Setting("emails", "More author emails", "Comma separated; your commits are found by each repository's "
                "user.email, plus these"),
    ), help="The Git tab shows each repository's branch, uncommitted changes and unpushed commits; your commits "
            "in them (any branch) go into the weekly report. Test checks the paths."),
    Section("kernel", "CVEs", KernelConfig, (
        Setting("repo", "kernel-source checkout", "Where scripts/check-kernel-fix and your origin refs live"),
        Setting("user", "User", "users/<user>/<branch>/for-next. Leave empty to use git user.email."),
        Setting("fetch", "git fetch first", "Run git fetch origin before each check"),
        Setting("check_script", "Run check-kernel-fix", "Find which branches still need a fix (slow)"),
        Setting("refresh_hours", "Script cache (hours)", "Re-run check-kernel-fix per CVE after this long"),
        Setting("gitfix_branches", "Git-fixes branches", "Comma separated; the Git-fixes tab lists upstream fixes "
                "for patches you backported to these"),
        Setting("gitfix_hours", "Git-fixes cache (hours)", "Check again after this long"),
        Setting("gitfix_fetch", "Fetch upstream for git-fixes", "git fetch in the upstream clone first, at most "
                "once per that time (remote refs only)"),
        Setting("linux_git", "Upstream Linux clone", "Where backported commits come from. Empty: $LINUX_GIT"),
        Setting("branch_suffix", "Work branch suffix", "Backports are committed to the local <branch><suffix>"),
        Setting("worktree_dir", "Worktree directory", "One git worktree per work branch; your checkout is "
                "never touched"),
        Setting("scratch_dir", "Scratch directory", "Where sequence-patch expands kernel trees (~2 GB). Keep it "
                "on tmpfs (/dev/shm) to spare the disk. {user} is the user above."),
        Setting("rapid", "Use rapidquilt", "sequence-patch --rapid: one fast run with per-hunk hints. Off, or "
                "without rapidquilt: --fast plus a patch(1) dry-run."),
        Setting("signature", "Acked-by", "Empty: the repo's git user.name <user.email>"),
        Setting("compile", "Compile backports", "Build the objects of the files a patch touches, with "
                "config/x86_64/default, before offering to commit it"),
        Setting("viewer", "Patch viewer (command line)", "For `dashboard backport` on the command line: the patch "
                "text is piped into it, e.g. tig or less -R. The TUI uses its own viewer."),
        Setting("diff_viewer", "Side-by-side viewer", "Compares an AI suggestion with the original. {left} and "
                "{right} are the two files, e.g. nvim -R -O {left} {right} (as they are), nvim -d -R {left} {right} (aligned diff), meld. Empty: built-in."),
        Setting("editor", "Editor", "For \"edit by hand\" on a backport; {file} is the patch, e.g. nvim, "
                "emacs -nw {file}. Empty: $VISUAL, $EDITOR, else nvim, vim or vi."),
        Setting("alt_scan", "Let alt-lookup scan", "scripts/alt-commits/alt-lookup finds cherry-picks and "
                "duplicates. On: it builds/refreshes its database when needed (~30 s). Off: --no-scan."),
    ), help="CVEs come from the open Bugzilla bugs assigned to you. The backport helper never pushes."),
    Section("ollama", "Ollama", OllamaConfig, (
        Setting("url", "Server URL"),
        Setting("fallback_urls", "Fallback servers", "Comma separated URLs, tried in order when the server above "
                "can't be reached or doesn't have the model"),
        Setting("model", "Model", "Empty disables AI writing. Test lists the models on the server."),
        Setting("temperature", "Temperature"),
        Setting("timeout", "Timeout (s)", "Per report item"),
        Setting("num_ctx", "Context window (tokens)", "0 = the model's maximum. Used for all requests, since Ollama "
                "reloads the model when it changes."),
        Setting("backport_model", "Backport model", "For adapting patches that don't apply. Empty: the model above."),
        Setting("backport_think", "Backport thinking", "off, low, medium or high: more is slower but better at code"),
        Setting("backport_timeout", "Backport timeout (s)", "Per model reply; large prompts are slow without a big GPU"),
        Setting("tool_budget", "Code lookups per attempt", "How many functions/symbols/history queries the model may make"),
        Setting("attempts", "Attempts per patch", "Each retry gets the previous apply or compile errors"),
        Setting("compile_check", "Compile check", "Build the touched objects before offering an adapted patch"),
    )),
    Section("mail", "Mail", MailConfig, (
        Setting("to", "List address", "Where the weekly report goes, e.g. suse-labs@suse.de"),
        Setting("test_to", "Test address", "An address of your own, for trying it out"),
        Setting("account", "msmtp account", "From ~/.msmtprc (msmtp -a). Empty: msmtp's default account"),
        Setting("sender", "From", "Empty: the msmtp account's from address"),
        Setting("cc", "Cc on list mails", "Comma separated; empty for none"),
        Setting("subject", "Subject", "{first_line} is the report's header line"),
    ), help="ctrl+e in the report screen mails the report. It always asks which address and shows the "
            "email first; nothing is sent otherwise. Test: msmtp --pretend and --serverinfo (connects to "
            "the server, sends nothing)."),
    Section("report", "Report", ReportConfig, (
        Setting("name", "Name", "Shown in the report header, e.g. your login"),
        Setting("header", "Header", "Placeholders: {name} {weeks} {week} {year} {start} {end}"),
        Setting("dir", "Save directory"),
        Setting("width", "Line width"),
    )),
)

SECTION = {s.name: s for s in SECTIONS}


def default(section: Section, key: str):
    f = next(f for f in fields(section.cls) if f.name == key)
    return f.default if f.default is not MISSING else f.default_factory()


def kind(section: Section, key: str) -> type:
    """The declared type (not the default's: ``refresh_hours: float = 6``), with list[str] -> list."""
    hint = get_type_hints(section.cls)[key]
    return get_origin(hint) or hint


def read_raw(path: Path) -> dict:
    """The file's tables; a broken file reads as empty (load_config reports it)."""
    try:
        return tomllib.loads(path.read_text()) if path.exists() else {}
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return {}


def readable(path: Path) -> bool:
    try:
        tomllib.loads(path.read_text())
        return True
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return False


def form_values(path: Path) -> dict[str, dict]:
    """What the form starts with: the file's values, defaults for the rest."""
    raw = read_raw(path)
    return {
        s.name: {st.key: raw.get(s.name, {}).get(st.key, default(s, st.key)) for st in s.settings}
        for s in SECTIONS
    }


def parse_value(section: Section, key: str, text) -> object:
    """Form text -> typed value. Raises ValueError with a readable message."""
    expected = kind(section, key)
    if expected is bool:
        return bool(text)
    text = str(text).strip()
    if expected is list:
        return [part.strip() for part in text.split(",") if part.strip()]
    if expected in (int, float):
        try:
            value = expected(text)
            # Keep whole numbers as ints, so an unchanged "6" still equals the default.
            return int(value) if isinstance(value, float) and value.is_integer() else value
        except ValueError:
            raise ValueError(f"{section.title}: {key} must be a number") from None
    return text


def fallback_notes(values: dict[str, dict]) -> dict[str, list[str]]:
    """Where empty settings get their value from, per section, for the form to show."""
    notes: dict[str, list[str]] = {s.name: [] for s in SECTIONS}
    bz = values["bugzilla"]
    if not bz["api_key"]:
        if os.environ.get("BUGZILLA_API_KEY"):
            notes["bugzilla"].append("API key: using $BUGZILLA_API_KEY")
        elif _bugzillarc_key(bz["url"]):
            notes["bugzilla"].append("API key: using the key in ~/.bugzillarc")
        else:
            notes["bugzilla"].append("API key: none found, Bugzilla is off")
    if not values["jira"]["token"]:
        notes["jira"].append("Token: using $JIRA_TOKEN" if os.environ.get("JIRA_TOKEN")
                             else "Token: none set, Jira is off")
    obs = values["obs"]
    if not obs["user"]:
        user = _oscrc_user(obs["apiurl"])
        notes["obs"].append(f"User: {user} (from oscrc)" if user else "User: none in oscrc, OBS is off")
    kern = values["kernel"]
    repo = Path(str(kern["repo"])).expanduser()
    if not (repo / ".git").exists():
        notes["kernel"].append(f"{repo} is not a git checkout, CVE tracking is off")
    else:
        user = kern["user"] or _git_user(repo)
        if not kern["user"]:
            notes["kernel"].append(f"User: {user} (from git user.email)" if user else "User: not found, CVEs are off")
        scratch = str(kern["scratch_dir"])
        if "{user}" in scratch:
            notes["kernel"].append(f"Scratch directory: {scratch.format(user=user or getpass.getuser())}")
    if kern["rapid"] and not shutil.which("rapidquilt"):
        notes["kernel"].append("rapidquilt is not installed; apply checks use --fast and patch(1)")
    return notes


# Writing TOML

def toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    # JSON string escapes are valid TOML basic-string escapes.
    return json.dumps(str(value), ensure_ascii=False)


def render_toml(data: dict[str, dict]) -> str:
    out = ["# Dashboard configuration, written by the settings screen (S).",
           "# Settings left at their default are omitted.", ""]
    scalars = {k: v for k, v in data.items() if not isinstance(v, dict)}
    out += [f"{key} = {toml_value(value)}" for key, value in scalars.items()]
    if scalars:
        out.append("")
    for name, table in data.items():
        if not isinstance(table, dict) or not table:
            continue
        if any(isinstance(v, dict) for v in table.values()):
            raise ValueError(f"[{name}] has nested tables, which the settings screen can't write")
        section = SECTION.get(name)
        if section:
            out.append(f"# {section.title}")
        out.append(f"[{name}]")
        for key, value in table.items():
            out.append(f"{key} = {toml_value(value)}")
        out.append("")
    return "\n".join(out)


def save(path: Path, values: dict[str, dict]) -> None:
    """Write ``values`` (typed, per section) to ``path``, keeping keys the form doesn't manage.

    A file that can't be parsed is kept as <name>.broken first, so nothing in it is lost.
    """
    if path.exists() and not readable(path):
        shutil.copyfile(path, path.with_name(path.name + ".broken"))
    data = read_raw(path)
    for section in SECTIONS:
        table = data.setdefault(section.name, {})
        for st in section.settings:
            value = values[section.name][st.key]
            if value == default(section, st.key):
                table.pop(st.key, None)
            else:
                table[st.key] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".toml.tmp")
    tmp.write_text(render_toml(data))
    # The file can hold API keys and tokens.
    tmp.chmod(0o600)
    tmp.replace(path)


# Connection tests: each takes the section's form values and returns a message
# or raises with one.

class TestFailed(Exception):
    pass


def section_config(section: Section, values: dict):
    known = {f.name for f in fields(section.cls)}
    return section.cls(**{k: v for k, v in values.items() if k in known})


async def test_bugzilla(values: dict) -> str:
    cfg = section_config(SECTION["bugzilla"], values)
    key = cfg.api_key or os.environ.get("BUGZILLA_API_KEY", "") or _bugzillarc_key(cfg.url)
    if not cfg.email or not key:
        raise TestFailed("Needs an email and an API key")
    async with httpx.AsyncClient(base_url=cfg.url, timeout=30) as client:
        resp = await client.get("/rest/user", params={"names": cfg.email, "api_key": key})
    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    if resp.is_error or data.get("error"):
        raise TestFailed(data.get("message") or f"HTTP {resp.status_code}")
    users = data.get("users", [])
    if not users:
        raise TestFailed(f"No Bugzilla user {cfg.email}")
    return f"Logged in; {cfg.email} is {users[0].get('real_name') or users[0].get('name')}"


async def test_jira(values: dict) -> str:
    cfg = section_config(SECTION["jira"], values)
    token = cfg.token or os.environ.get("JIRA_TOKEN", "")
    if not token:
        raise TestFailed("Needs a personal access token")
    async with httpx.AsyncClient(base_url=cfg.url, timeout=30,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/json"}) as client:
        resp = await client.get("/rest/api/2/myself")
    if resp.status_code == 401:
        raise TestFailed("The token was rejected")
    if resp.is_error:
        raise TestFailed(f"HTTP {resp.status_code}")
    me = resp.json()
    return f"Logged in as {me.get('displayName') or me.get('name')}"


async def test_obs(values: dict) -> str:
    cfg = section_config(SECTION["obs"], values)
    user = cfg.user or _oscrc_user(cfg.apiurl)
    if not shutil.which("osc"):
        raise TestFailed("osc is not installed")
    if not user:
        raise TestFailed("No user set and none in oscrc")
    proc = await asyncio.create_subprocess_exec(
        "osc", "-A", cfg.apiurl, "api", f"/person/{user}", stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True,
    )
    out, err = await asyncio.wait_for(proc.communicate(), 60)
    if proc.returncode != 0:
        from dashboard.sources.obs import osc_error

        raise TestFailed(osc_error(out, err, proc.returncode).removeprefix("OBS: "))
    return f"osc works; {user} found on {cfg.apiurl}"


async def test_github(values: dict) -> str:
    from dashboard.sources import SourceError, github

    try:
        return await github.test(section_config(SECTION["github"], values))
    except SourceError as exc:
        raise TestFailed(str(exc)) from None


async def test_git(values: dict) -> str:
    from dashboard.sources import SourceError, localgit

    try:
        return await localgit.test(section_config(SECTION["git"], values))
    except SourceError as exc:
        raise TestFailed(str(exc)) from None


async def test_kernel(values: dict) -> str:
    cfg = section_config(SECTION["kernel"], values)
    repo = cfg.path
    if not (repo / ".git").exists():
        raise TestFailed(f"{repo} is not a git checkout")
    user = cfg.user or _git_user(repo)
    if not user:
        raise TestFailed("No user set and no git user.email in the repo")
    proc = await asyncio.create_subprocess_exec(
        "git", "for-each-ref", "--format=%(refname)", f"refs/remotes/origin/users/{user}/", cwd=repo,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
    )
    out, _ = await proc.communicate()
    for_next = [r for r in out.decode().split() if r.endswith("/for-next")]
    script = (repo / "scripts" / "check-kernel-fix").exists()
    if not for_next:
        raise TestFailed(f"No origin/users/{user}/*/for-next branches; wrong user, or never fetched?")
    return (f"{len(for_next)} for-next branches for {user}; "
            + ("check-kernel-fix found" if script else "scripts/check-kernel-fix is missing"))


async def test_ollama(values: dict) -> str:
    """Every server (the main one and the fallbacks); fails only when none can be used."""
    cfg = section_config(SECTION["ollama"], values)
    if len(cfg.urls) == 1:
        return await test_ollama_server(cfg, cfg.url)
    lines, usable = [], 0
    for url in cfg.urls:
        try:
            lines.append(f"{url}: {await test_ollama_server(cfg, url)}")
            usable += 1
        except TestFailed as exc:
            lines.append(f"{url}: ✗ {exc}")
    if not usable:
        raise TestFailed("no server can be used. " + " | ".join(lines))
    return " | ".join(lines)


async def test_ollama_server(cfg, url: str) -> str:
    try:
        async with httpx.AsyncClient(base_url=url, timeout=15) as client:
            resp = await client.get("/api/tags")
    except httpx.TransportError as exc:
        raise TestFailed(f"Cannot reach {url}: {exc}") from exc
    if resp.is_error:
        raise TestFailed(f"HTTP {resp.status_code}")
    models = sorted(m["name"] for m in resp.json().get("models", []))
    listing = ", ".join(models) or "none"
    from dashboard.ollama import has_model

    for model in dict.fromkeys(m for m in (cfg.model, cfg.backport_model) if m):
        if not has_model(models, model):
            raise TestFailed(f"Model {model} is not on the server. Available: {listing}")
    message = f"Server OK. Models: {listing}"
    if cfg.assistant_model:
        async with httpx.AsyncClient(base_url=url, timeout=15) as client:
            show = await client.post("/api/show", json={"model": cfg.assistant_model})
        caps = show.json().get("capabilities", []) if show.is_success else []
        if caps and "tools" not in caps:
            raise TestFailed(f"Backport model {cfg.assistant_model} doesn't support tool calls")
        if caps:
            message += (f". Backport model {cfg.assistant_model}: tools"
                        + (", thinking" if "thinking" in caps else ", no thinking"))
    return message


async def test_mail(values: dict) -> str:
    from dashboard import mail
    from dashboard.sources import SourceError

    cfg = section_config(SECTION["mail"], values)
    try:
        await mail.pretend(cfg)
        frm = await mail.sender(cfg)
        info = await mail.serverinfo(cfg)
    except SourceError as exc:
        raise TestFailed(str(exc)) from None
    server = next((line.strip() for line in info.splitlines() if "server at" in line.lower()), "the server")
    return f"msmtp can send as {frm}: reached {server.rstrip(':')} (no mail was sent)"


TESTS = {"bugzilla": test_bugzilla, "jira": test_jira, "obs": test_obs, "github": test_github, "git": test_git, "kernel": test_kernel,
         "ollama": test_ollama, "mail": test_mail}


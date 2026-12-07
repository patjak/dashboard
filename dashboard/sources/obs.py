"""Open Build Service, via ``osc api`` so osc's existing credentials are reused.

Collects the packages I maintain (directly, every package in configured projects, or in my home
project and its subprojects), their build results, and open requests involving me.

For the report: requests, my commits to those packages, and for home packages that OBS syncs from
git (``<scmsync>``, e.g. src.opensuse.org) my commits in that repository, read from its public
Gitea API, since OBS only mirrors them.
"""

from __future__ import annotations

import asyncio
import shutil
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
import fnmatch
import re
from urllib.parse import quote, urlsplit

import httpx

from dashboard import logs
from dashboard.config import ObsConfig
from dashboard.models import Activity, Item, package_label, parse_time
from dashboard.sources import SourceError, kill_tree

FAILED_CODES = {"failed", "unresolvable", "broken"}
# Limit concurrent osc processes so we don't hammer the API.
MAX_PARALLEL = 4


OSC_TIMEOUT = 120  # seconds per call


def osc_error(out: bytes, err: bytes, code: int) -> str:
    """A readable message for a failed osc call."""
    text = (out + b"\n" + err).decode(errors="replace")
    if "Password required" in text or "EOFError" in text:
        return (f"OBS: {NEEDS_PASSWORD} (stored credentials expired?). "
                "Run `osc api /about` in a terminal once, then refresh (r).")
    lines = err.decode(errors="replace").strip().splitlines()
    return f"OBS: {lines[-1] if lines else f'osc exited with {code}'}"


async def osc_api(apiurl: str, path: str) -> ET.Element:
    if not shutil.which("osc"):
        raise SourceError("OBS: osc is not installed")
    # start_new_session: no controlling terminal. When its stored credentials expire, osc asks
    # for a password on /dev/tty (not stdin), which would silently eat the dashboard's keys.
    proc = await asyncio.create_subprocess_exec(
        "osc", "-A", apiurl, "api", path,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), OSC_TIMEOUT)
    except asyncio.TimeoutError:
        kill_tree(proc)
        raise SourceError(f"OBS: osc didn't answer within {OSC_TIMEOUT}s") from None
    except asyncio.CancelledError:
        kill_tree(proc)
        raise
    if proc.returncode != 0:
        logs.command_failed(["osc", "-A", apiurl, "api", path], proc.returncode,
                            (out + b"\n" + err).decode(errors="replace"))
        raise SourceError(osc_error(out, err, proc.returncode))
    return ET.fromstring(out)


NEEDS_PASSWORD = "osc needs your password"


async def store_password(cfg: ObsConfig, password: str) -> None:
    """Give osc its password again (after its stored credentials expired), from a dialog.

    The password is checked against the API first, so a typo doesn't end up stored. Then
    osc gets it on stdin, the way it would read it from a terminal: its keyring backend
    stores it. Raises SourceError with what went wrong.
    """
    async with httpx.AsyncClient(timeout=30) as client:
        try:
            resp = await client.get(f"{cfg.apiurl.rstrip('/')}/person/{quote(cfg.user)}",
                                    auth=(cfg.user, password))
        except httpx.TransportError as exc:
            raise SourceError(f"OBS: couldn't check the password: {exc}") from exc
    if resp.status_code == 401:
        raise SourceError("OBS: that password was not accepted")
    if resp.is_error:
        raise SourceError(f"OBS: checking the password failed (HTTP {resp.status_code})")
    proc = await asyncio.create_subprocess_exec(
        "osc", "-A", cfg.apiurl, "api", "/about",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate((password + "\n").encode()), OSC_TIMEOUT)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        kill_tree(proc)
        raise
    if proc.returncode != 0:
        raise SourceError(osc_error(out, err, proc.returncode))
    try:
        await osc_api(cfg.apiurl, "/about")  # does osc keep it?
    except SourceError as exc:
        if NEEDS_PASSWORD in str(exc):
            raise SourceError("OBS: osc accepted the password but doesn't keep it; check credentials_mgr_class "
                              "in your oscrc") from None
        raise


def parse_maintained(root: ET.Element) -> list[tuple[str, str]]:
    return [(p.get("project"), p.get("name")) for p in root.iter("package")]


def parse_project_packages(project: str, root: ET.Element) -> list[tuple[str, str]]:
    return [(project, e.get("name")) for e in root.iter("entry")]


def parse_build_results(root: ET.Element) -> dict[str, list[tuple[str, str, str]]]:
    """Map package -> [(repository, arch, code)], folding multibuild flavors into the base package."""
    results: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for result in root.iter("result"):
        for status in result.iter("status"):
            pkg = status.get("package", "").split(":")[0]
            results[pkg].append((result.get("repository"), result.get("arch"), status.get("code")))
    return results


def package_item(project: str, name: str, web_url: str, builds: list[tuple[str, str, str]] | None) -> Item:
    status, detail, attention = "", f"Project: {project}", False
    if builds is not None:
        failed = sorted({f"{repo}/{arch}: {code}" for repo, arch, code in builds if code in FAILED_CODES})
        building = sum(code in ("building", "scheduled", "dispatching", "finished", "signing") for _, _, code in builds)
        ok = sum(code == "succeeded" for _, _, code in builds)
        if failed:
            status, attention = f"failed ({len(failed)})", True
            detail += "\nFailures:\n  " + "\n  ".join(failed)
        elif building:
            status = f"building ({building})"
        elif ok:
            status = "succeeded"
        else:
            status = "no builds"
        detail += f"\nResults: {ok} succeeded, {building} in progress, {len(failed)} failed"
    return Item(
        source="obs",
        id=f"{project}/{name}",
        title=name,
        status=status,
        url=f"{web_url.rstrip('/')}/package/show/{project}/{name}",
        kind="package",
        detail=detail,
        attention=attention,
    )


def describe_actions(req: ET.Element) -> list[str]:
    """One line per action, e.g. "submit home:me/foo -> openSUSE:Factory/foo"."""
    desc = []
    for action in req.findall("action"):
        src, tgt = action.find("source"), action.find("target")
        line = action.get("type", "")
        if src is not None:
            line += f" {src.get('project')}/{src.get('package') or ''}".rstrip("/")
        if tgt is not None:
            line += f" -> {tgt.get('project')}/{tgt.get('package') or ''}".rstrip("/")
        desc.append(line)
    return desc


def parse_requests(root: ET.Element, web_url: str, user: str) -> list[Item]:
    items = []
    for req in root.iter("request"):
        state = req.find("state")
        actions = req.findall("action")
        desc = describe_actions(req)
        open_reviews = [
            r.get("by_user") or r.get("by_group") or r.get("by_project") or ""
            for r in req.findall("review")
            if r.get("state") == "new"
        ]
        # Requests I created are just being tracked; anyone else's wants my review or acceptance.
        needs_me = user in open_reviews or req.get("creator") != user
        detail = "\n".join(desc)
        detail += f"\nCreator: {req.get('creator')}"
        if open_reviews:
            detail += f"\nOpen reviews: {', '.join(open_reviews)}"
        description = (req.findtext("description") or "").strip()
        if description:
            detail += f"\n\n{description}"
        first_target = actions[0].find("target") if actions else None
        items.append(
            Item(
                source="obs",
                id=f"SR#{req.get('id')}",
                title=desc[0] if desc else (description.splitlines() or [""])[0],
                status=state.get("name", "") if state is not None else "",
                url=f"{web_url.rstrip('/')}/request/show/{req.get('id')}",
                updated=state.get("when", "") if state is not None else "",
                kind="request",
                detail=detail,
                attention=needs_me,
                extra={"target": first_target.get("project") if first_target is not None else ""},
            )
        )
    return items


def limited_api(cfg: ObsConfig):
    sem = asyncio.Semaphore(MAX_PARALLEL)

    async def api(path: str) -> ET.Element:
        async with sem:
            return await osc_api(cfg.apiurl, path)

    return api


def chosen_home_package(cfg: ObsConfig, project: str, package: str) -> bool:
    """Is it one of ``home_packages`` (project/package or a pattern)? With none chosen, all are."""
    name = f"{project}/{package}"
    return not cfg.home_packages or any(fnmatch.fnmatchcase(name, p.strip()) for p in cfg.home_packages)


async def home_packages(cfg: ObsConfig, api) -> set[tuple[str, str]]:
    """The tracked packages in home:<user> and its subprojects (when ``home`` is on)."""
    if not cfg.home or not cfg.user:
        return set()
    return {(p, n) for p, n in await all_home_packages(cfg, api) if chosen_home_package(cfg, p, n)}


async def home_package_choices(cfg: ObsConfig) -> list[dict]:
    """For the settings picker: every package in the home projects."""
    found = sorted(await all_home_packages(cfg, limited_api(cfg)))
    return [{"name": f"{p}/{n}", "description": "", "why": ""} for p, n in found]


async def all_home_packages(cfg: ObsConfig, api) -> set[tuple[str, str]]:
    """Every package in home:<user> and its subprojects."""
    if not cfg.user:
        return set()
    home = f"home:{cfg.user}"
    root = await api(f"/search/project/id?match={quote(f'@name={home!r} or starts-with(@name,{home + chr(58)!r})')}")
    projects = sorted(p.get("name") for p in root.iter("project") if p.get("name"))
    listings = await asyncio.gather(*(api(f"/source/{quote(p)}") for p in projects), return_exceptions=True)
    packages = set()
    for project, listing in zip(projects, listings):
        if isinstance(listing, SourceError):
            continue  # one unreadable project shouldn't hide the others
        if isinstance(listing, BaseException):
            raise listing
        packages.update(parse_project_packages(project, listing))
    return packages


async def maintained_packages(cfg: ObsConfig, api, home: set[tuple[str, str]] | None = None) -> set[tuple[str, str]]:
    """(project, package) pairs I maintain directly, via a configured project, or in my home projects."""
    user_match = quote(f"person/@userid='{cfg.user}'")
    maintained_xml, home_found, *project_xmls = await asyncio.gather(
        api(f"/search/package/id?match={user_match}"),
        home_packages(cfg, api) if home is None else asyncio.sleep(0, home),
        *(api(f"/source/{quote(p)}") for p in cfg.projects),
    )
    packages = set(parse_maintained(maintained_xml)) | home_found
    for project, root in zip(cfg.projects, project_xmls):
        packages.update(parse_project_packages(project, root))
    return packages


async def fetch(cfg: ObsConfig) -> list[Item]:
    api = limited_api(cfg)
    packages, requests_xml = await asyncio.gather(
        maintained_packages(cfg, api),
        api(f"/request?view=collection&user={quote(cfg.user)}&states=new,review"),
    )

    builds: dict[str, dict[str, list]] = {}
    if cfg.check_builds and packages:
        by_project: dict[str, list[str]] = defaultdict(list)
        for project, name in packages:
            by_project[project].append(name)

        async def project_results(project: str, names: list[str]):
            query = "&".join(f"package={quote(n)}" for n in sorted(names))
            try:
                return project, parse_build_results(await api(f"/build/{quote(project)}/_result?{query}"))
            except SourceError:
                # One broken project shouldn't hide everything else.
                return project, {}

        builds = dict(await asyncio.gather(*(project_results(p, n) for p, n in by_project.items())))

    items = parse_requests(requests_xml, cfg.web_url, cfg.user)
    for project, name in sorted(packages):
        project_builds = builds.get(project) if cfg.check_builds else None
        pkg_builds = project_builds.get(name, []) if project_builds is not None else None
        items.append(package_item(project, name, cfg.web_url, pkg_builds))
    return items


# Weekly activity

def request_activities(requests: Iterable[ET.Element], user: str, start: datetime, end: datetime,
                       packages: Iterable[tuple[str, str]] = ()) -> list[Activity]:
    """Requests I created, decided on or reviewed, and outcomes of my own requests.

    Requests touching one of my ``packages`` are filed under that package, so a
    package's commits and submissions end up in one report entry.
    """
    by_name = {name: project for project, name in packages}
    out = []

    def in_range(ts: str | None) -> bool:
        t = parse_time(ts or "")
        return t is not None and start <= t < end

    for req in requests:
        rid, state = req.get("id"), req.find("state")
        action = req.find("action")
        tgt = action.find("target") if action is not None else None
        src = action.find("source") if action is not None else None
        pkg = next(
            (e.get("package") for e in (tgt, src) if e is not None and e.get("package") in by_name), None
        )
        if pkg:
            ref, title = package_label(by_name[pkg], pkg)
            base = dict(key=f"obs:{by_name[pkg]}/{pkg}", ref=ref, title=title)
            target = tgt.get("project") if tgt is not None else ""
            prefix = f"SR#{rid} {action.get('type')} to {target}" if target else f"SR#{rid}"
        else:
            desc = describe_actions(req)
            base = dict(key=f"obs:SR#{rid}", ref=f"SR#{rid}", title=desc[0] if desc else "")
            prefix = "Request"

        def add(when: str, what: str) -> None:
            out.append(Activity(**base, when=when, text=f"{prefix}: {what}"))

        mine = req.get("creator") == user
        if state is not None and mine and in_range(state.get("created")):
            add(state.get("created"), "submitted")
        if state is not None and in_range(state.get("when")):
            name, who = state.get("name", ""), state.get("who", "")
            if who == user and name in ("accepted", "declined", "revoked"):
                add(state.get("when"), name)
            elif mine and who != user and name in ("accepted", "declined"):
                add(state.get("when"), f"{name} by {who}")
        for review in req.findall("review"):
            if review.get("who") == user and review.get("state") in ("accepted", "declined") and in_range(review.get("when")):
                add(review.get("when"), f"reviewed ({review.get('state')})")
    return out


def commit_activities(project: str, package: str, root: ET.Element, user: str,
                      start: datetime, end: datetime) -> list[Activity]:
    out = []
    for rev in root.iter("revision"):
        if rev.findtext("user") != user:
            continue
        when = datetime.fromtimestamp(int(rev.findtext("time") or 0), timezone.utc)
        if not start <= when < end:
            continue
        comment = (rev.findtext("comment") or "").strip()
        if SYNC_RE.match(comment):
            continue  # OBS syncing from git: the git commits are the work
        first = comment.splitlines()[0].lstrip("- ").strip() if comment else ""
        if rev.get("rev") == "1":
            text = f"Created the package: {first}" if first else "Created the package"
        else:
            text = f"Committed: {first}" if first else f"Committed r{rev.get('rev')}"
        ref, title = package_label(project, package)
        out.append(Activity(key=f"obs:{project}/{package}", ref=ref, title=title, when=when.isoformat(), text=text))
    return out


GIT_TRANSPORT: httpx.AsyncBaseTransport | None = None  # tests replace it
SYNC_RE = re.compile(r"^\[info=[0-9a-f]+\]$")  # a revision made by OBS's scmsync


def scm_repo(url: str) -> tuple[str, str, str] | None:
    """(base URL, owner/repo, branch) of an scmsync URL like https://src.opensuse.org/me/pkg#main."""
    parts = urlsplit(url.strip())
    path = parts.path.strip("/").removesuffix(".git")
    if parts.scheme not in ("http", "https") or not parts.netloc or path.count("/") != 1:
        return None
    return f"{parts.scheme}://{parts.netloc}", path, parts.fragment


def git_activities(commits: list[dict], project: str, package: str, user: str,
                   start: datetime, end: datetime) -> list[Activity]:
    """My commits (Gitea API JSON) in [start, end): the repository's first one created the package."""
    out = []
    ref, title = package_label(project, package)
    for c in commits:
        if ((c.get("author") or {}).get("login") or "").lower() != user.lower():
            continue
        info = c.get("commit") or {}
        when = (info.get("author") or {}).get("date", "")
        ts = parse_time(when)
        if not ts or not start <= ts < end:
            continue
        first = (info.get("message") or "").strip().splitlines()[0:1]
        first = first[0].strip() if first else ""
        text = "Created the package" if not c.get("parents") else "Committed"
        out.append(Activity(key=f"obs:{project}/{package}", ref=ref, title=title, when=ts.isoformat(),
                            text=f"{text}: {first}" if first else text))
    return out


async def gitea_commits(url: str, start: datetime, end: datetime) -> list[dict]:
    """Commits of an scmsync repository in the period, from its public Gitea API ([] if it isn't one)."""
    repo = scm_repo(url)
    if not repo:
        return []
    base, path, branch = repo
    iso = lambda t: t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    params = {"since": iso(start - timedelta(days=1)), "until": iso(end + timedelta(days=1)), "limit": 50,
              "stat": "false", "verification": "false", "files": "false"}
    if branch:
        params["sha"] = branch
    try:
        async with httpx.AsyncClient(base_url=base, timeout=30, transport=GIT_TRANSPORT) as client:
            resp = await client.get(f"/api/v1/repos/{path}/commits", params=params)
    except httpx.TransportError as exc:
        raise SourceError(f"OBS: {base}/{path}: {exc}") from exc
    if resp.status_code in (404, 409):  # not a Gitea, or an empty repository
        return []
    if resp.is_error:
        raise SourceError(f"OBS: {base}/{path}: HTTP {resp.status_code}")
    data = resp.json()
    return data if isinstance(data, list) else []


async def activity(cfg: ObsConfig, start: datetime, end: datetime) -> list[Activity]:
    api = limited_api(cfg)
    # OBS stores UTC without a zone; pad the coarse filter by a day, filter exactly afterwards.
    since = (start.astimezone(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    u = cfg.user
    queries = [
        f"(@creator='{u}' or state/@who='{u}') and state/@when>='{since}'",
        f"review/@by_user='{u}' and state/@when>='{since}'",
    ]
    home = await home_packages(cfg, api)
    packages, *request_roots = await asyncio.gather(
        maintained_packages(cfg, api, home),
        *(api(f"/search/request?match={quote(q)}") for q in queries),
    )

    # A request can match both queries.
    unique = {req.get("id"): req for root in request_roots for req in root.iter("request")}
    out = request_activities(unique.values(), u, start, end, packages)

    async def history(project: str, package: str) -> list[Activity]:
        try:
            if (project, package) in home:
                meta = await api(f"/source/{quote(project)}/{quote(package)}/_meta")
                if scm := (meta.findtext("scmsync") or "").strip():
                    return git_activities(await gitea_commits(scm, start, end), project, package, u, start, end)
            root = await api(f"/source/{quote(project)}/{quote(package)}/_history?limit=50")
            acts = commit_activities(project, package, root, u, start, end)
            if any(a.text.startswith("Created the package") for a in acts):
                # Revision 1 of a link is a branch (osc branch), not a new package.
                link = (await api(f"/source/{quote(project)}/{quote(package)}")).find("linkinfo")
                if link is not None and link.get("project"):
                    origin = f"{link.get('project')}/{link.get('package') or package}"
                    for a in acts:
                        if a.text.startswith("Created the package"):
                            a.text = f"Branched from {origin}"
        except SourceError:
            return []
        return acts

    for acts in await asyncio.gather(*(history(p, n) for p, n in sorted(packages))):
        out += acts
    return out

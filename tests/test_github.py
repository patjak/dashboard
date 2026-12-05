import asyncio
import json
from datetime import datetime, timezone

import pytest

from dashboard.config import GitHubConfig, load_config
from dashboard.sources import SourceError, github
from dashboard.store import Store

START = datetime(2026, 11, 23, tzinfo=timezone.utc)
END = datetime(2026, 11, 30, tzinfo=timezone.utc)


def pr(number, repo="me/tool", author="me", private=False, reviewers=(), decision="", checks="SUCCESS", draft=False):
    return {"__typename": "PullRequest", "number": number, "title": f"PR {number}", "state": "OPEN",
            "url": f"https://github.com/{repo}/pull/{number}", "updatedAt": f"2026-11-2{number % 10}T10:00:00Z",
            "isDraft": draft, "repository": {"nameWithOwner": repo, "isPrivate": private}, "author": {"login": author},
            "assignees": {"nodes": []}, "labels": {"nodes": [{"name": "bug"}]}, "reviewDecision": decision,
            "reviewRequests": {"nodes": [{"requestedReviewer": {"login": r}} for r in reviewers]},
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": checks}}}]}}


def notification(ident, repo, kind, url, reason, private=False):
    return {"id": ident, "reason": reason, "unread": True, "updated_at": "2026-11-28T09:00:00Z",
            "subject": {"title": f"{kind} {ident}", "url": url, "type": kind},
            "repository": {"full_name": repo, "private": private, "html_url": f"https://github.com/{repo}"}}


class FakeGh:
    """Answers the gh calls the source makes; records them."""

    def __init__(self, logged_in=("me",)):
        self.logged_in = set(logged_in)
        self.calls = []
        self.search = {"involves": {"nodes": []}, "review": {"nodes": []}}
        self.notifications = []
        self.events = []
        self.contributions = []
        self.lookup = {}

    async def __call__(self, args, token="", stdin=None, timeout=60):
        self.calls.append(args)
        out = lambda data: (0, json.dumps(data), "")  # noqa: E731
        if args[:2] == ["auth", "token"]:
            user = args[args.index("--user") + 1]
            return (0, f"tok-{user}\n", "") if user in self.logged_in else (1, "", "no account found")
        if args[:2] == ["api", "graphql"]:
            query = json.loads(stdin)["query"]
            if "involves:" in query or "$involves" in query:
                return out({"data": self.search})
            if "contributionsCollection" in query:
                return out({"data": {"user": {"id": "U_me", "contributionsCollection": {
                    "commitContributionsByRepository": self.contributions}}}})
            self.last_lookup = query
            return out({"data": self.lookup})
        path = args[1]
        if path.startswith("/notifications"):
            return out([self.notifications])  # --slurp: a list of pages
        if "/events" in path:
            return out(self.events if "page=1" in path else [])
        if path == "/user":
            return out({"login": token.removeprefix("tok-")})
        if path == "/rate_limit":
            return out({"resources": {"core": {"remaining": 4990, "limit": 5000}}})
        raise AssertionError(args)


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGh()
    monkeypatch.setattr(github, "_gh", fake)
    github.forget_tokens()
    yield fake
    github.forget_tokens()


def test_the_tab(gh):
    gh.search["involves"]["nodes"] = [pr(1), pr(2, author="other", reviewers=["me"]), pr(3, private=True),
                                      pr(4, checks="FAILURE"), pr(5, draft=True)]
    gh.search["review"]["nodes"] = [pr(2, author="other", reviewers=["me"])]  # in both: listed once
    gh.notifications = [
        notification("10", "me/tool", "PullRequest", "https://api.github.com/repos/me/tool/pulls/1", "mention"),
        notification("11", "x/lib", "Release", "https://api.github.com/repos/x/lib/releases/9", "subscribed"),
        notification("12", "x/secret", "Issue", "https://api.github.com/repos/x/secret/issues/2", "mention", private=True),
    ]
    items = {i.id: i for i in asyncio.run(github.fetch(GitHubConfig(accounts=["me"])))}
    assert set(items) == {"me/tool#1", "me/tool#2", "me/tool#4", "me/tool#5", "x/lib Release 11"}  # no private ones
    assert items["me/tool#2"].status == "review requested" and items["me/tool#2"].attention
    assert items["me/tool#4"].status == "checks failing" and items["me/tool#4"].attention
    assert items["me/tool#5"].status == "draft" and not items["me/tool#5"].attention
    one = items["me/tool#1"]  # the search result, with the notification's reason
    assert one.kind == "pr" and one.attention and one.status == "mentioned" and "Unread notification: mentioned" in one.detail
    release = items["x/lib Release 11"]
    assert release.url == "https://github.com/x/lib/releases" and not release.attention and release.priority == "Release"
    assert ["auth", "token", "--hostname", "github.com", "--user", "me"] in gh.calls

    gh.calls.clear()
    asyncio.run(github.fetch(GitHubConfig(accounts=["me"], notifications=False)))
    assert not any(c[1].startswith("/notifications") for c in gh.calls if c[0] == "api" and c[1] != "graphql")


def test_an_account_that_isnt_logged_in(gh):
    gh.search["involves"]["nodes"] = [pr(1)]
    with pytest.raises(github.PartialResult) as found:
        asyncio.run(github.fetch(GitHubConfig(accounts=["me", "work"])))
    assert [i.id for i in found.value.items] == ["me/tool#1"] and "work isn't logged in to gh" in str(found.value)
    with pytest.raises(SourceError, match="gh auth login"):
        asyncio.run(github.fetch(GitHubConfig(accounts=["work"])))


def test_report_repos():
    cfg = GitHubConfig(report_repos=["SUSE/kernel-tools", "openSUSE/*", "me"])
    assert github.in_report(cfg, "suse/kernel-tools") and github.in_report(cfg, "opensuse/anything")
    assert github.in_report(cfg, "me/tool") and not github.in_report(cfg, "other/tool")
    assert github.listed_exactly(cfg, "SUSE/kernel-tools") and not github.listed_exactly(cfg, "openSUSE/x")


def event(kind, repo, when, payload, public=True):
    return {"type": kind, "repo": {"name": repo}, "created_at": when, "public": public, "payload": payload}


def test_activity_for_the_report(gh):
    gh.events = [
        event("IssueCommentEvent", "me/tool", "2026-11-24T10:00:00Z",
              {"action": "created", "issue": {"number": 3, "title": "Crash"}, "comment": {"body": "Fixed in main.\n> quoted"}}),
        event("PullRequestEvent", "me/tool", "2026-11-25T10:00:00Z", {"action": "opened", "number": 7, "pull_request": {"number": 7}}),
        event("PullRequestEvent", "me/tool", "2026-11-26T10:00:00Z", {"action": "merged", "number": 7, "pull_request": {"number": 7}}),
        event("PullRequestReviewEvent", "me/tool", "2026-11-26T11:00:00Z",
              {"action": "created", "review": {"state": "approved", "body": None}, "pull_request": {"number": 8}}),
        event("ReleaseEvent", "me/tool", "2026-11-27T10:00:00Z", {"action": "published", "release": {"tag_name": "v1.2"}}),
        event("IssueCommentEvent", "other/thing", "2026-11-24T10:00:00Z",  # not a report repo
              {"action": "created", "issue": {"number": 1, "title": "x"}, "comment": {"body": "hi"}}),
        event("IssueCommentEvent", "me/tool", "2026-11-20T10:00:00Z",  # before the period
              {"action": "created", "issue": {"number": 2, "title": "old"}, "comment": {"body": "old"}}),
        event("IssueCommentEvent", "me/hidden", "2026-11-24T10:00:00Z",
              {"action": "created", "issue": {"number": 1, "title": "x"}, "comment": {"body": "x"}}, public=False),
    ]
    gh.contributions = [
        {"repository": {"nameWithOwner": "me/tool", "isPrivate": False, "description": "A tool"}, "contributions": {"totalCount": 3}},
        {"repository": {"nameWithOwner": "other/thing", "isPrivate": False, "description": ""}, "contributions": {"totalCount": 9}},
    ]
    gh.lookup = {"r0": {"description": "A tool", "n7": {"title": "Add a flag"}, "n8": {"title": "Fix docs"},
                        "defaultBranchRef": {"target": {"history": {"nodes": [
                            {"messageHeadline": "Third"}, {"messageHeadline": "Second"}, {"messageHeadline": "First"}]}}}}}
    cfg = GitHubConfig(accounts=["me"], report_repos=["me/*"])
    acts = asyncio.run(github.activity(cfg, START, END))
    got = {(a.ref, a.title, a.text, a.detail) for a in acts}
    assert got == {
        ("me/tool#3", "Crash", "Commented", "Fixed in main."),
        ("me/tool#7", "Add a flag", "Opened the pull request", ""),
        ("me/tool#7", "Add a flag", "Merged", ""),
        ("me/tool#8", "Fix docs", "Approved", ""),
        ("me/tool", "A tool", "Released v1.2", ""),
        ("me/tool", "A tool", "3 commits: First; Second; Third", ""),
    }
    assert "U_me" in gh.last_lookup and "issueOrPullRequest(number: 7)" in gh.last_lookup
    # No repos chosen: nothing is asked for.
    gh.calls.clear()
    assert asyncio.run(github.activity(GitHubConfig(accounts=["me"]), START, END)) == [] and gh.calls == []


def test_the_report_has_it(gh, tmp_path):
    from dashboard import report

    gh.events = [event("IssueCommentEvent", "me/tool", "2026-11-24T10:00:00Z",
                       {"action": "created", "issue": {"number": 3, "title": "Crash"}, "comment": {"body": "Fixed."}})]
    gh.lookup = {"r0": {"description": "A tool"}}
    cfg = load_config(tmp_path / "config.toml")
    cfg.github.accounts, cfg.github.report_repos = ["me"], ["me/tool"]
    text, errors = asyncio.run(report.generate(cfg, Store(":memory:"), report.Period(START.astimezone())))
    assert errors == [] and "- [me/tool#3] Crash" in text and 'Commented: "Fixed."' in text


def test_settings_test(gh):
    assert "me: logged in (4990/5000" in asyncio.run(github.test(GitHubConfig(accounts=["me"])))
    with pytest.raises(SourceError, match="work isn't logged in"):
        asyncio.run(github.test(GitHubConfig(accounts=["me", "work"])))


def test_the_github_tab_and_R(monkeypatch, tmp_path):
    from textual.widgets import TabbedContent

    from dashboard.app import Dashboard
    from dashboard.models import Item

    store = Store(":memory:")
    store.save_cache("github", [Item("github", "me/tool#1", "PR 1", status="review requested", priority="PR",
                                     kind="pr", attention=True, extra={"repo": "me/tool", "accounts": ["me"], "reasons": []})])
    path = tmp_path / "config.toml"
    cfg = load_config(path)
    cfg.github.accounts = ["me"]
    app = Dashboard(cfg, store)
    monkeypatch.setattr(app, "action_refresh", lambda: None)

    async def run():
        async with app.run_test(size=(180, 45)) as pilot:
            await pilot.press("9")
            await pilot.pause()
            assert app.query_one(TabbedContent).active == "github"
            assert str(app.table("github").get_row_at(0)[1]) == "me/tool#1"
            assert "left out (R adds it)" in str(app.query_one("#detail-text").render())
            await pilot.press("R")
            await pilot.pause()
            assert app.config.github.report_repos == ["me/tool"] and 'report_repos = ["me/tool"]' in path.read_text()
            assert "me/tool is included" in str(app.query_one("#detail-text").render())
            await pilot.press("R")
            await pilot.pause()
            assert app.config.github.report_repos == []
            app.config.github.report_repos = ["me/*"]  # a pattern: R doesn't undo it
            await pilot.press("R")
            await pilot.pause()
            assert app.config.github.report_repos == ["me/*"]
            await pilot.press("1")
            await pilot.pause()
            assert any(str(app.table("overview").get_row_at(i)[2]) == "me/tool#1"
                       for i in range(app.table("overview").row_count))  # needs attention

    asyncio.run(run())

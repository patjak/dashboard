import xml.etree.ElementTree as ET

from dashboard.sources import bugzilla, jira, obs

EMAIL = "me@example.com"


def test_parse_bugs_needinfo_and_priority():
    data = {
        "bugs": [
            {
                "id": 1,
                "summary": "Crash",
                "status": "NEW",
                "resolution": "",
                "priority": "P2 - High",
                "severity": "Major",
                "product": "SLES",
                "component": "Kernel",
                "last_change_time": "2026-08-06T12:50:37Z",
                "flags": [{"name": "needinfo", "status": "?", "requestee": EMAIL, "setter": "boss@example.com"}],
            },
            {
                "id": 2,
                "summary": "Other",
                "status": "RESOLVED",
                "resolution": "FIXED",
                "priority": "P5 - None",
                "flags": [{"name": "needinfo", "status": "?", "requestee": "someone@else"}],
            },
        ]
    }
    first, second = bugzilla.parse_bugs(data, "https://bz.example/", EMAIL)
    assert first.key == "bugzilla:1"
    assert first.priority == "P2"
    assert first.attention
    assert "boss@example.com" in first.detail
    assert first.url == "https://bz.example/show_bug.cgi?id=1"
    assert second.status == "RESOLVED/FIXED"
    assert not second.attention


def test_parse_jira_issues():
    data = {
        "issues": [
            {
                "key": "PED-123",
                "fields": {
                    "summary": "Do things",
                    "status": {"name": "In Progress"},
                    "priority": None,
                    "updated": "2026-11-01T10:00:00.000+0000",
                    "issuetype": {"name": "Task"},
                    "project": {"name": "PED"},
                    "reporter": {"displayName": "Someone"},
                },
            }
        ]
    }
    (issue,) = jira.parse_issues(data, "https://jira.example")
    assert issue.id == "PED-123"
    assert issue.status == "In Progress"
    assert issue.priority == ""
    assert issue.kind == "task"
    assert issue.url == "https://jira.example/browse/PED-123"
    assert "Reporter: Someone" in issue.detail


def test_obs_build_results_and_package_status():
    root = ET.fromstring(
        """<resultlist>
          <result repository="TW" arch="x86_64"><status package="foo" code="failed"/>
            <status package="foo:flavor" code="succeeded"/><status package="bar" code="succeeded"/></result>
          <result repository="TW" arch="i586"><status package="foo" code="unresolvable"/>
            <status package="bar" code="building"/></result>
        </resultlist>"""
    )
    results = obs.parse_build_results(root)
    assert len(results["foo"]) == 3

    foo = obs.package_item("prj", "foo", "https://obs.example", results["foo"])
    assert foo.attention and foo.status == "failed (2)"
    assert "TW/x86_64: failed" in foo.detail

    bar = obs.package_item("prj", "bar", "https://obs.example", results["bar"])
    assert not bar.attention and bar.status == "building (1)"
    assert bar.url == "https://obs.example/package/show/prj/bar"

    unchecked = obs.package_item("prj", "baz", "https://obs.example", None)
    assert unchecked.status == ""


def test_obs_requests():
    root = ET.fromstring(
        """<collection>
          <request id="10" creator="other">
            <action type="submit"><source project="home:other" package="foo"/>
              <target project="prj" package="foo"/></action>
            <state name="new" when="2026-11-01T10:00:00"/>
            <description>update foo</description>
          </request>
          <request id="11" creator="me">
            <action type="submit"><source project="home:me" package="bar"/>
              <target project="openSUSE:Factory" package="bar"/></action>
            <state name="review" when="2026-11-02T10:00:00"/>
            <review state="new" by_group="factory-staging"/>
          </request>
        </collection>"""
    )
    theirs, mine = obs.parse_requests(root, "https://obs.example", "me")
    assert theirs.id == "SR#10" and theirs.attention
    assert theirs.title == "submit home:other/foo -> prj/foo"
    assert not mine.attention
    assert "factory-staging" in mine.detail
    assert mine.url == "https://obs.example/request/show/11"


def test_get_with_retry(monkeypatch):
    import asyncio

    import httpx

    from dashboard import sources

    waits = []

    async def no_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(sources.asyncio, "sleep", no_sleep)

    def server(script):
        calls = []

        def handler(request):
            calls.append(request.url.path)
            step = script.pop(0)
            if step == "drop":
                raise httpx.ConnectError("connection reset")
            status, headers = step
            return httpx.Response(status, headers=headers, json={})

        return httpx.MockTransport(handler), calls

    async def get(script, **kw):
        transport, calls = server(script)
        async with httpx.AsyncClient(base_url="https://bz", transport=transport) as client:
            return await sources.get_with_retry(client, "/rest/bug", **kw), calls

    resp, calls = asyncio.run(get([(429, {"retry-after": "7"}), (200, {})]))
    assert resp.status_code == 200 and len(calls) == 2 and waits == [7.0]

    waits.clear()
    resp, calls = asyncio.run(get(["drop", (503, {}), (200, {})]))
    assert resp.status_code == 200 and waits == [1, 2]

    waits.clear()
    resp, calls = asyncio.run(get([(429, {"retry-after": "3600"}), (502, {}), (502, {})]))
    assert resp.status_code == 502 and len(calls) == 3 and waits == [sources.MAX_WAIT, 2]  # capped

    resp, calls = asyncio.run(get([(404, {})]))
    assert resp.status_code == 404 and len(calls) == 1  # not retried

    try:
        asyncio.run(get(["drop", "drop", "drop"]))
    except httpx.ConnectError:
        pass
    else:
        raise AssertionError("a persistent network error must surface")

import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone

import pytest

from dashboard import report
from dashboard.models import Activity, JournalEntry
from dashboard.sources import bugzilla, jira, obs
from dashboard.store import Store

START = datetime(2026, 11, 23, tzinfo=timezone.utc)
END = datetime(2026, 11, 30, tzinfo=timezone.utc)
WEEK_48 = report.parse_period("2026-W48")
EMAIL = "me@example.com"


def test_parse_period():
    today = date(2026, 11, 30)  # a Monday in week 49: report day

    def parsed(spec):
        p = report.parse_period(spec, today)
        return p.start.date(), p.weeks, p.label, p.week_numbers

    assert parsed(None) == (date(2026, 11, 23), 1, "2026-W48", "48")
    assert parsed("last") == parsed(None)
    assert parsed("this") == (date(2026, 11, 30), 1, "2026-W49", "49")
    assert parsed("3") == (date(2026, 11, 9), 3, "2026-W46-W48", "46-48")
    assert parsed("2026-w46..2026-W48") == parsed("3")
    assert parsed("2025-W52..2026-W01") == (date(2025, 12, 22), 2, "2025-W52-2026-W01", "52-1")
    assert report.parse_period("3", today).end.date() == date(2026, 11, 30)
    for bad in ("yesterday", "0", "2026-W48..2026-W46"):
        with pytest.raises(ValueError):
            report.parse_period(bad, today)


def test_merge_texts():
    assert report.merge_texts(["Commented", "Status: NEW -> IN_PROGRESS", "Commented",
                               "SR#1 submit to X: submitted", "SR#1 submit to X: accepted"]) == [
        "Commented (2x)",
        "Status: NEW -> IN_PROGRESS",
        "SR#1 submit to X: submitted, accepted",
    ]


def test_build_and_render():
    activities = [
        Activity("bugzilla:1", "Bug 1", "Display blinks", "2026-11-24T10:00:00Z", "Commented"),
        Activity("bugzilla:1", "Bug 1", "Display blinks", "2026-11-25T10:00:00Z", "Commented"),
        Activity("obs:prj/pkg", "Package prj/pkg", "", "2026-11-23T09:00:00Z", "Committed: Update to 1.0"),
        Activity("bugzilla:2", "Bug 2", "Needs info", "2026-11-26T09:00:00Z", "Commented"),
    ]
    journal = [
        JournalEntry(1, "2026-11-25T12:00:00+00:00", "Bisected to a commit in drm-tip", "RED",
                     "bugzilla:1", "Bug 1", "Display blinks"),
        JournalEntry(2, "2026-11-26T12:00:00+00:00", "Hackweek planning", "GREEN"),
    ]
    entries = report.build_entries(activities, journal, attention={"bugzilla:2"})
    assert [(e.key, e.rating) for e in entries] == [
        ("bugzilla:1", "RED"),
        ("bugzilla:2", "YELLOW"),
        ("obs:prj/pkg", "GREEN"),
        ("journal:2", "GREEN"),
    ]
    text = report.render(entries, WEEK_48, name="me", width=40)
    assert text == """\
work report - me - week 48

[RED]

- [Bug 1] Display blinks
  Commented (2x)
  Bisected to a commit in drm-tip

[YELLOW]

- [Bug 2] Needs info
  Commented

[GREEN]

- [Package prj/pkg]
  Committed: Update to 1.0

- Hackweek planning
"""


def test_render_multi_week_header():
    period = report.parse_period("2026-W46..2026-W48")
    assert report.render([], period, name="me").startswith("work report - me - weeks 46-48\n")
    custom = report.render([], period, header="{name}: {start} to {end}", name="me")
    assert custom.startswith("me: 2026-11-09 to 2026-11-29\n")


def test_render_matches_labs_example():
    journal = [
        JournalEntry(1, "2026-11-24T10:00:00+00:00", "Backported to fixes/linux-6.4 and SL-16.0.", "GREEN",
                     "bugzilla:1281143", "Bug 1281143",
                     "VUL-0: CVE-2026-89810: kernel: drm/amdkfd: Fix error path at svm_migrate_copy_to_ram"),
        JournalEntry(2, "2026-11-25T10:00:00+00:00", "Backported to SL-16.0.", "GREEN",
                     "bugzilla:1278209", "Bug 1278209",
                     "VUL-0: CVE-2026-74419: kernel: accel/amdxdna: Adjust size for copy_to_user()"),
    ]
    text = report.render(report.build_entries([], journal, set()), WEEK_48, name="pjakobsson")
    assert text == """\
work report - pjakobsson - week 48

[GREEN]

- [Bug 1281143] VUL-0: CVE-2026-89810: kernel: drm/amdkfd: Fix error path
  at svm_migrate_copy_to_ram
  Backported to fixes/linux-6.4 and SL-16.0.

- [Bug 1278209] VUL-0: CVE-2026-74419: kernel: accel/amdxdna: Adjust size
  for copy_to_user()
  Backported to SL-16.0.
"""


def test_render_empty_week():
    assert "Nothing recorded." in report.render([], WEEK_48)


def test_bugzilla_activities():
    bug = {"id": 7, "summary": "Crash"}
    history = [
        {"who": EMAIL, "when": "2026-11-24T10:00:00Z", "changes": [
            {"field_name": "status", "removed": "NEW", "added": "IN_PROGRESS"},
            {"field_name": "cc", "removed": "", "added": "x@y"},
            {"field_name": "flagtypes.name", "removed": f"needinfo?({EMAIL})", "added": ""},
        ]},
        {"who": EMAIL, "when": "2026-11-20T10:00:00Z", "changes": [  # before the week
            {"field_name": "resolution", "removed": "", "added": "FIXED"}]},
        {"who": "other@x", "when": "2026-11-24T10:00:00Z", "changes": [
            {"field_name": "status", "removed": "IN_PROGRESS", "added": "RESOLVED"}]},
    ]
    texts = [a.text for a in bugzilla.history_activities(bug, history, EMAIL, START, END)]
    assert texts == ["Status: NEW -> IN_PROGRESS", "Answered needinfo"]

    comments = [
        {"creator": EMAIL, "time": "2026-11-24T10:00:00Z", "count": 0},
        {"creator": EMAIL, "time": "2026-11-25T10:00:00Z", "count": 3},
        {"creator": "other@x", "time": "2026-11-25T10:00:00Z", "count": 4},
    ]
    acts = bugzilla.comment_activities(bug, comments, EMAIL, START, END)
    assert [(a.ref, a.text) for a in acts] == [("Bug 7", "Reported"), ("Bug 7", "Commented")]


def test_jira_activities():
    issue = {
        "key": "PED-1",
        "fields": {
            "summary": "Feature",
            "created": "2026-11-24T10:00:00.000+0000",
            "reporter": {"name": "me"},
            "comment": {"comments": [
                {"author": {"name": "me"}, "created": "2026-11-25T10:00:00.000+0000"},
                {"author": {"name": "other"}, "created": "2026-11-25T11:00:00.000+0000"},
            ]},
        },
        "changelog": {"histories": [
            {"author": {"name": "me"}, "created": "2026-11-26T10:00:00.000+0000",
             "items": [{"field": "status", "fromString": "Open", "toString": "In Progress"},
                       {"field": "Rank", "fromString": "", "toString": ""}]},
        ]},
    }
    texts = [a.text for a in jira.issue_activities(issue, "me", START, END)]
    assert texts == ["Created", "Commented", "Status: Open -> In Progress"]


def test_obs_request_activities_grouped_by_package():
    root = ET.fromstring("""<collection>
      <request id="5" creator="me">
        <action type="submit"><source project="prj" package="pkg"/>
          <target project="openSUSE:Factory" package="pkg"/></action>
        <state name="accepted" who="dimstar" when="2026-11-25T10:00:00" created="2026-11-24T10:00:00"/>
      </request>
      <request id="6" creator="other">
        <action type="submit"><source project="home:other" package="thing"/>
          <target project="devel" package="thing"/></action>
        <state name="declined" who="me" when="2026-11-26T10:00:00" created="2026-11-01T10:00:00"/>
      </request>
    </collection>""")
    acts = obs.request_activities(root.iter("request"), "me", START, END, packages={("prj", "pkg")})
    assert [(a.key, a.ref, a.title, a.text) for a in acts] == [
        ("obs:prj/pkg", "Package prj/pkg", "", "SR#5 submit to openSUSE:Factory: submitted"),
        ("obs:prj/pkg", "Package prj/pkg", "", "SR#5 submit to openSUSE:Factory: accepted by dimstar"),
        ("obs:SR#6", "SR#6", "submit home:other/thing -> devel/thing", "Request: declined"),
    ]


def test_obs_commit_activities():
    in_week = int(datetime(2026, 11, 24, tzinfo=timezone.utc).timestamp())
    root = ET.fromstring(f"""<revisionlist>
      <revision rev="1"><time>{in_week}</time><user>me</user><comment>New package</comment></revision>
      <revision rev="4"><time>{in_week}</time><user>me</user><comment>- Update to 2.0
- fix build</comment></revision>
      <revision rev="2"><time>{in_week}</time><user>other</user><comment>x</comment></revision>
      <revision rev="3"><time>{in_week - 30 * 86400}</time><user>me</user><comment>old</comment></revision>
      <revision rev="5"><time>{in_week}</time><user>me</user><comment>[info=7cf21f638737]</comment></revision>
    </revisionlist>""")
    acts = obs.commit_activities("prj", "pkg", root, "me", START, END)
    assert [(a.key, a.text) for a in acts] == [("obs:prj/pkg", "Created the package: New package"),
                                               ("obs:prj/pkg", "Committed: Update to 2.0")]  # no scmsync revision


def test_store_journal_and_topic_events():
    store = Store(":memory:")
    topic = store.add_topic("Hackweek")
    store.update_topic(topic.id, status="active")
    store.update_topic(topic.id, notes="no status change")
    store.update_topic(topic.id, status="done")
    texts = [a.text for a in store.topic_activities("2000", "9999")]
    assert texts == ["Started", "Status: open -> active", "Done"]

    store.add_journal("in range", "YELLOW", ts="2026-11-24T10:00:00+00:00")
    store.add_journal("too old", ts="2026-11-01T10:00:00+00:00")
    week = store.journal(report.utc_iso(START), report.utc_iso(END))
    assert [(e.text, e.rating) for e in week] == [("in range", "YELLOW")]
    store.update_journal(week[0].id, "edited", "RED")
    assert store.journal_entry(week[0].id).rating == "RED"
    store.delete_journal(week[0].id)
    assert len(store.journal()) == 1


def test_comments_in_the_report():
    from datetime import datetime, timezone

    from dashboard.models import Activity, comment_text, excerpt

    long = "Bisected the hang to the new lock in foo_probe(); " + "the device waits for the lock forever. " * 8
    acts = [
        Activity("jira:PED-1", "PED-1", "Feature", "2026-11-24T10:00:00Z", "Status: Open -> In Progress"),
        Activity("jira:PED-1", "PED-1", "Feature", "2026-11-24T11:00:00Z", "Commented", detail=comment_text(long)),
        Activity("jira:PED-1", "PED-1", "Feature", "2026-11-25T11:00:00Z", "Commented", detail="Patch sent upstream."),
    ]
    [e] = report.build_entries(acts, [], set())
    assert e.actions == ["Status: Open -> In Progress"]
    assert e.comments == [comment_text(long), "Patch sent upstream."]
    assert e.activity[0] == "Status: Open -> In Progress"
    assert e.activity[1].startswith('Commented: "Bisected the hang') and e.activity[1].endswith('…"')
    assert len(e.activity[1]) < 180
    assert e.activity[2] == 'Commented: "Patch sent upstream."'
    assert excerpt("short") == "short"


def test_comment_text_drops_quotes_and_caps():
    from dashboard.models import comment_text

    text = "(In reply to Someone from comment #3)\n> their words\n> more\nMy answer:\n\n  it works now."
    assert comment_text(text) == "My answer: it works now."
    capped = comment_text("word " * 2000, limit=100)
    assert len(capped) <= 104 and capped.endswith("[…]")


def test_jira_markup_as_plain_text():
    from dashboard.sources.jira import plain_text

    markup = ("h3. Analysis\n[~jdoe] the crash is in *foo()*, see [the log|https://x/y].\n"
              "{quote}their earlier words{quote}\n{code:c}x = 1;{code}\n{noformat}" + "log line\n" * 60
              + "{noformat}\n{color:red}fixed{color}")
    assert plain_text(markup) == ("Analysis @jdoe the crash is in *foo()*, see the log. x = 1; "
                                  "[60 lines of code/log] fixed")


def test_jira_comments_keep_their_text():
    from datetime import datetime, timezone

    from dashboard.sources.jira import issue_activities

    issue = {"key": "PED-1", "fields": {"summary": "S", "comment": {"comments": [
        {"author": {"name": "me"}, "created": "2026-11-24T10:00:00.000+0000", "body": "Found the [~x] bug."},
        {"author": {"name": "other"}, "created": "2026-11-24T11:00:00.000+0000", "body": "not mine"},
    ]}}}
    start = datetime(2026, 11, 23, tzinfo=timezone.utc)
    acts = issue_activities(issue, "me", start, datetime(2026, 11, 30, tzinfo=timezone.utc))
    assert [(a.text, a.detail) for a in acts] == [("Commented", "Found the @x bug.")]


def test_bugzilla_comments_keep_their_text_private_too():
    from datetime import datetime, timezone

    from dashboard.sources.bugzilla import comment_activities

    comments = [{"creator": "me@suse.com", "time": "2026-11-24T10:00:00Z", "count": 2, "is_private": True,
                 "text": "(In reply to X from comment #1)\n> why?\nBecause the lock is taken twice."}]
    start = datetime(2026, 11, 23, tzinfo=timezone.utc)
    acts = comment_activities({"id": 1, "summary": "S"}, comments, "me@suse.com", start,
                              datetime(2026, 11, 30, tzinfo=timezone.utc))
    assert [(a.text, a.detail) for a in acts] == [("Commented", "Because the lock is taken twice.")]


def test_kernel_history_only_for_the_ai(monkeypatch, tmp_path):
    import asyncio
    from datetime import date

    from dashboard import ai
    from dashboard.config import load_config
    from dashboard.models import Activity
    from dashboard.sources import kernel
    from dashboard.store import Store

    cfg = load_config(tmp_path / "config.toml")
    repo = tmp_path / "ks"
    (repo / ".git").mkdir(parents=True)
    cfg.kernel.repo, cfg.kernel.user = str(repo), "me"
    store = Store(":memory:")
    store.set_cve_assignment({"CVE-2026-1": {"bug": "11", "title": "VUL-0: CVE-2026-1: kernel: x"}})
    period = report.parse_period("2026-W48", date(2026, 11, 30))

    async def collect(config, store_, period_):
        return [Activity("jira:PED-7", "PED-7", "Feature", "2026-11-24T10:00:00+00:00", "Commented",
                         detail="Backports are in.")], [], []

    async def history(cfg_, start, end):
        return [kernel.KernelCommit("i2c: Use polling (jsc#PED-7).", ["jsc#PED-7"], {"SL-16.1": "merged"},
                                    "2026-11-25T10:00:00+00:00"),
                kernel.KernelCommit("drm/x: Fix y (CVE-2026-1 bsc#11).", ["CVE-2026-1", "bsc#11"],
                                    {"SL-16.0": "for-next"}, "2026-11-25T10:00:00+00:00"),
                kernel.KernelCommit("blacklist.conf: Revert z", [], {"SL-16.1": "for-next"},
                                    "2026-11-26T10:00:00+00:00")]

    prompts = {}

    async def write_descriptions(cfg_, items, progress=None, transport=None):
        prompts.update(items)
        # The AI writes for PED-7 and Bug 11 but fails on the kernel-source catch-all.
        return {i: f"described {label}" for i, (label, _) in enumerate(items) if "Kernel" not in label}, []

    monkeypatch.setattr(report, "collect", collect)
    monkeypatch.setattr(report.kernel, "history", history)
    monkeypatch.setattr(ai, "write_descriptions", write_descriptions)

    shown = []
    plain, _ = asyncio.run(report.generate(cfg, store, period, kernel_info=shown.append))
    assert shown == []  # no AI: nothing is passed, nothing shown
    assert "i2c" not in plain and "Bug 11" not in plain and "Kernel backports" not in plain

    text, errors = asyncio.run(report.generate(cfg, store, period, use_ai=True, kernel_info=shown.append))
    assert len(shown) == 1 and "- i2c: Use polling (jsc#PED-7). [SL-16.1 (merged)]" in shown[0]
    assert errors == []
    assert "My kernel-source commits this period" in prompts["PED-7"]
    assert "- i2c: Use polling (jsc#PED-7). [SL-16.1 (merged)]" in prompts["PED-7"]
    assert "drm/x: Fix y (CVE-2026-1 bsc#11). [SL-16.0 (for-next)]" in prompts["Bug 11"]
    assert "blacklist.conf: Revert z" in prompts["Kernel backports and maintenance (kernel-source)"]
    assert "described PED-7" in text and "described Bug 11" in text
    assert "[Bug 11] VUL-0: CVE-2026-1" in text  # a new entry, titled from the tracked CVE
    assert "Kernel backports" not in text  # AI-only entry without a description: left out


def test_kernel_summary_shows_what_the_ai_gets():
    from datetime import date

    period = report.parse_period("2026-W48", date(2026, 11, 30))
    entries = [report.Entry("jira:PED-7", "PED-7", "Feature", kernel=["i2c: x (jsc#PED-7). [SL-16.1 (merged)]"]),
               report.Entry("bugzilla:5", "Bug 5", "No commits"),
               report.Entry(report.KERNEL_OTHER, "", "Kernel backports and maintenance (kernel-source)",
                            kernel=["blacklist.conf: y [SL-16.1 (for-next)]"], ai_only=True)]
    text = report.kernel_summary(entries, period)
    assert "[PED-7] Feature\n  - i2c: x (jsc#PED-7). [SL-16.1 (merged)]" in text
    assert "Kernel backports and maintenance (kernel-source)  (added for the AI" in text
    assert "Bug 5" not in text and text.endswith("2 commits under 2 items.")
    assert "No commits of yours" in report.kernel_summary(entries[1:2], period)
    assert report.kernel_summary(entries, period, "kernel-source isn't set up").endswith("isn't set up")

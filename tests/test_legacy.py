import hashlib
from datetime import date

from dashboard import legacy, report
from dashboard.store import Store

XML = """<?xml version="1.0"?>
<storage>
  <login><apikey>secret</apikey></login>
  <bug><id>1281143</id>
    <entry><date>2026-11-25 12:15:25</date><text>Backported to fixes/linux-6.4 and SL-16.0</text></entry>
  </bug>
  <bug><id>1000</id></bug>
  <topic><title>DRM backport</title><date>2026-10-10</date><status>NEW</status>
    <entry><date>2026-11-20</date><text>Continued work on the backport.</text></entry>
    <entry><date></date><text>no date</text></entry>
  </topic>
  <topic><title>Old conference</title><date>2026-01-30 08:57:48</date><status>NEW</status>
    <entry><date>2026-01-30 08:57:55</date><text>Registered for the conference.</text></entry>
  </topic>
  <package><project>openSUSE:Factory</project><package>igsc</package><repo>r</repo><arch>x86_64</arch>
    <entry><date>2025-09-26 13:34:46</date><text>Updated to version 1.0.0</text></entry>
  </package>
  <gitfix><subject>drm: fix</subject><hash>abc123</hash><release>SLE15-SP3</release>
    <date>2021-09-27 14:23:51</date><status>BACKPORTED</status></gitfix>
</storage>
"""


def test_parse_date_is_utc_iso():
    assert legacy.parse_date("2026-11-25 12:15:25").endswith("+00:00")
    assert legacy.parse_date("2026-11-25")[:10] == "2026-11-25"  # noon local stays on the day
    assert legacy.parse_date("") is None and legacy.parse_date("soon") is None


def test_import(tmp_path):
    xml = tmp_path / "dashboard.xml"
    xml.write_text(XML)
    before = hashlib.sha256(xml.read_bytes()).digest()

    data = legacy.parse(xml)
    assert data.skipped == 1
    store = Store(":memory:")
    titles = {"bugzilla:1281143": "VUL-0: CVE-2026-89810: kernel: drm/amdkfd: Fix error path"}
    stats = legacy.import_into(store, data, titles, today=date(2026, 11, 27))
    assert (stats.topics, stats.done_topics, stats.tracked, stats.journal, stats.gitfixes) == (2, 1, 3, 4, 1)

    topics = {t.title: t for t in store.topics()}
    assert topics["DRM backport"].status == "open"
    assert topics["Old conference"].status == "done"
    assert topics["DRM backport"].created.startswith("2026-10-10")
    # Imported topics don't show up as "Started" in this week's report.
    assert store.topic_activities("2000", "9999") == []

    assert {t["key"]: t["title"] for t in store.tracked()} == {
        "bugzilla:1281143": titles["bugzilla:1281143"],
        "bugzilla:1000": "",
        "obs:openSUSE:Factory/igsc": "",
    }
    bug_note = next(e for e in store.journal() if e.item_key == "bugzilla:1281143")
    assert (bug_note.item_ref, bug_note.item_title, bug_note.rating) == ("Bug 1281143", titles["bugzilla:1281143"], "GREEN")

    # Imported entries land in reports for the weeks they were written (weeks 47-48).
    entries = report.build_entries([], store.journal("2026-11-16", "2026-11-30"), set())
    assert [e.ref or e.title for e in entries] == ["DRM backport", "Bug 1281143"]

    # Importing again adds nothing, and the XML is untouched.
    again = legacy.import_into(store, legacy.parse(xml), titles, today=date(2026, 11, 27))
    assert (again.topics, again.tracked, again.journal, again.gitfixes) == (0, 0, 0, 0)
    assert hashlib.sha256(xml.read_bytes()).digest() == before

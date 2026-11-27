from dashboard.models import Item
from dashboard.store import Store


def test_topics_lifecycle():
    store = Store(":memory:")
    a = store.add_topic("Write report", "some notes")
    b = store.add_topic("Investigate perf")
    store.update_topic(b.id, status="active")
    store.update_topic(a.id, status="done")

    assert [t.title for t in store.topics()] == ["Investigate perf", "Write report"]
    assert [t.title for t in store.topics(include_done=False)] == ["Investigate perf"]

    store.set_pinned(b.key, True)
    store.delete_topic(b.id)
    assert store.topic(b.id) is None
    assert store.annotation(b.key) == (False, "")


def test_annotations_keep_both_fields():
    store = Store(":memory:")
    store.set_note("bugzilla:1", "waiting on upstream")
    store.set_pinned("bugzilla:1", True)
    assert store.annotation("bugzilla:1") == (True, "waiting on upstream")
    store.set_pinned("bugzilla:1", False)
    assert store.annotation("bugzilla:1") == (False, "waiting on upstream")


def test_cache_roundtrip():
    store = Store(":memory:")
    items = [Item(source="jira", id="X-1", title="t", extra={"a": 1})]
    store.save_cache("jira", items)
    fetched, loaded = store.load_cache("jira")
    assert loaded == items
    assert fetched
    assert store.load_cache("obs") is None

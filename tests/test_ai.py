import asyncio
import json

import httpx

from dashboard import ai, report
from dashboard.config import BugzillaConfig, Config, JiraConfig, ObsConfig, OllamaConfig
from dashboard.models import Activity, Item
from dashboard.store import Store

CFG = OllamaConfig(model="test-model")


def ollama(answers):
    """A fake /api/chat that pops canned answers: str -> summary, int -> HTTP error."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        answer = answers.pop(0)
        if isinstance(answer, int):
            return httpx.Response(answer, json={"error": f'model "{body["model"]}" not found'})
        return httpx.Response(200, json={"message": {"content": answer}})

    return httpx.MockTransport(handler), seen


def test_item_prompt_separates_notes_from_activity():
    prompt = ai.item_prompt("Bug 1", "Crash", "RED", ["Commented (2x)"], ["Bisected it"], ["Current state: NEW"])
    assert prompt.startswith("Item: [Bug 1] Crash\n\nReport status: RED")
    assert "My notes on the work this period:\n- Bisected it" in prompt
    assert "Recorded activity this period:\n- Commented (2x)" in prompt
    assert "Background:\n- Current state: NEW" in prompt


def test_write_descriptions():
    transport, seen = ollama(['{"summary": "Backported  to\\nSL-16.0."}', "not json", '{"summary": "Done."}'])
    progress = []
    results, errors = asyncio.run(ai.write_descriptions(
        CFG, [("a", "p1"), ("b", "p2"), ("c", "p3")], lambda i, n: progress.append((i, n)), transport,
    ))
    assert results == {0: "Backported to SL-16.0.", 2: "Done."}
    assert errors == ["b: Ollama: unexpected answer from test-model"]
    assert progress == [(0, 3), (1, 3), (2, 3)]
    assert seen[0]["model"] == "test-model" and seen[0]["think"] is False
    assert seen[0]["messages"][1]["content"] == "p1"


def test_missing_model_stops_early():
    transport, seen = ollama([404, '{"summary": "unused"}'])
    results, errors = asyncio.run(ai.write_descriptions(CFG, [("a", "p1"), ("b", "p2")], transport=transport))
    assert results == {} and len(seen) == 1
    assert errors == ['Ollama: model "test-model" not found']


def test_generate_with_ai_keeps_format(monkeypatch):
    async def bugzilla_activity(cfg, start, end):
        return [
            Activity("bugzilla:1", "Bug 1", "Crash", start.isoformat(), "Commented"),
            Activity("bugzilla:2", "Bug 2", "Hang", start.isoformat(), "Commented"),
        ]

    prompts = []

    async def fake_write(cfg, items, progress=None):
        prompts.extend(items)
        return {0: "Bisected the crash to a drm-tip commit."}, ["Bug 2: Ollama: timeout"]

    monkeypatch.setitem(report.ACTIVITY_SOURCES, "bugzilla", bugzilla_activity)
    monkeypatch.setattr(ai, "write_descriptions", fake_write)
    store = Store(":memory:")
    store.save_cache("bugzilla", [Item(source="bugzilla", id="1", title="Crash", status="NEW",
                                       detail="SLES / Kernel", attention=True)])
    store.set_note("bugzilla:1", "only on Elkhart Lake")
    config = Config(BugzillaConfig(email="me@x", api_key="k"), JiraConfig(), ObsConfig(), ollama=CFG)
    config.report.name = "me"

    text, errors = asyncio.run(report.generate(config, store, report.parse_period("2026-W48"), use_ai=True))
    assert text == """\
work report - me - week 48

[YELLOW]

- [Bug 1] Crash
  Bisected the crash to a drm-tip commit.

[GREEN]

- [Bug 2] Hang
  Commented
"""
    assert errors == ["Bug 2: Ollama: timeout"]
    label, prompt = prompts[0]
    assert label == "Bug 1"
    assert "Current state: NEW" in prompt and "SLES / Kernel" in prompt
    assert "My note on this item: only on Elkhart Lake" in prompt


def test_item_prompt_includes_my_comments():
    prompt = ai.item_prompt("PED-1", "Feature", "GREEN", ["Status: Open -> In Progress"], [], [],
                            ["Bisected it to foo().", "Patch sent upstream."])
    assert "My comments on the item this period (oldest first):\n- Bisected it to foo().\n- Patch sent upstream." in prompt
    assert "notes and comments" in ai.SYSTEM_PROMPT

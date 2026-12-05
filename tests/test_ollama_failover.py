import asyncio
import json

import httpx
import pytest

from dashboard import ai, ollama, settings
from dashboard.config import OllamaConfig
from dashboard.review import Review, Subject
from dashboard.sources import SourceError

ONE, TWO = "http://one:11434", "http://two:11434"


@pytest.fixture(autouse=True)
def fresh():
    ollama._chosen.clear()
    yield
    ollama._chosen.clear()


class Servers:
    """Fake Ollama servers by host: ``down`` don't answer at all; ``models`` says what each has;
    ``chats_before_dying``: a server that answers this many chats and then goes away."""

    def __init__(self, models=None, down=(), chats_before_dying=None):
        self.models = models or {"one": ["m:latest"], "two": ["m:latest"]}
        self.down = set(down)
        self.dying = dict(chats_before_dying or {})
        self.calls = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        self.calls.append((host, path))
        if host in self.down:
            raise httpx.ConnectError("refused", request=request)
        if path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": n} for n in self.models.get(host, [])]})
        if path == "/api/show":
            return httpx.Response(200, json={"capabilities": ["completion", "tools"], "model_info": {"x.context_length": 4096}})
        if host in self.dying:
            if self.dying[host] == 0:
                raise httpx.ConnectError("gone", request=request)
            self.dying[host] -= 1
        body = json.loads(request.content)
        if "format" in body:  # the report
            return httpx.Response(200, json={"message": {"content": json.dumps({"summary": f"from {host}"})}})
        return httpx.Response(200, json={"message": {"content": f"answer from {host}"}})


def cfg(*fallbacks, url=ONE):
    return OllamaConfig(url=url, fallback_urls=list(fallbacks), model="m")


def test_choosing_a_server():
    one_only = Servers()
    assert asyncio.run(ollama.server(cfg(), "m", httpx.MockTransport(one_only))) == ONE
    assert one_only.calls == []  # no fallbacks: nothing is probed

    down = Servers(down={"one"})
    assert asyncio.run(ollama.server(cfg(TWO), "m", httpx.MockTransport(down))) == TWO
    assert down.calls == [("one", "/api/tags"), ("two", "/api/tags")]
    assert asyncio.run(ollama.server(cfg(TWO), "m", httpx.MockTransport(down))) == TWO
    assert len(down.calls) == 2  # remembered
    ollama.forget(cfg(TWO))

    lacking = Servers(models={"one": ["other:7b"], "two": ["m:latest"]})
    assert asyncio.run(ollama.server(cfg(TWO), "m", httpx.MockTransport(lacking))) == TWO
    ollama.forget(cfg(TWO))
    with pytest.raises(SourceError, match="one:11434 can't be reached.*two:11434 doesn't have m"):
        asyncio.run(ollama.server(cfg(TWO), "m", httpx.MockTransport(Servers(models={"two": []}, down={"one"}))))
    assert asyncio.run(ollama.server(cfg(TWO), "m", httpx.MockTransport(Servers()), skip={ONE})) == TWO
    assert cfg(TWO, ONE + "/", " ").urls == [ONE, TWO]  # each once


def test_the_report_goes_on_with_the_next_server():
    servers = Servers(chats_before_dying={"one": 1})
    items = [(f"item {n}", f"prompt {n}") for n in range(3)]
    results, errors = asyncio.run(ai.write_descriptions(cfg(TWO), items, transport=httpx.MockTransport(servers)))
    assert results == {0: "from one", 1: "from two", 2: "from two"} and errors == []
    # Without a fallback, it stops as before.
    ollama.forget(cfg(TWO))
    results, errors = asyncio.run(ai.write_descriptions(cfg(), items,
                                                        transport=httpx.MockTransport(Servers(down={"one"}))))
    assert results == {} and len(errors) == 1 and "cannot reach" in errors[0]
    # Every server gone: the items are skipped with one error.
    results, errors = asyncio.run(ai.write_descriptions(cfg(TWO), items,
                                                        transport=httpx.MockTransport(Servers(down={"one", "two"}))))
    assert results == {} and len(errors) == 1


def test_a_review_goes_on_with_the_next_server():
    servers = Servers(chats_before_dying={"one": 1})
    logged = []
    review = Review(cfg(TWO), Subject("pr", "PR", "Pull request x#1: t\n"), logged.append,
                    transport=httpx.MockTransport(servers))
    assert asyncio.run(review.start()) == "answer from one"
    assert asyncio.run(review.ask("and?")) == "answer from two"  # one died: the conversation went on on two
    assert any("one:11434 stopped answering" in line and "going on with http://two:11434" in line for line in logged)
    assert review.messages[-2] == {"role": "user", "content": "and?"}


def test_settings_test_lists_every_server(monkeypatch):
    servers = Servers(down={"one"})
    real = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(servers)
        return real(*args, **kwargs)

    monkeypatch.setattr(settings.httpx, "AsyncClient", client)
    values = {"url": ONE, "fallback_urls": [TWO], "model": "m", "backport_model": ""}
    message = asyncio.run(settings.test_ollama(values))
    assert f"{ONE}: ✗ Cannot reach" in message and f"{TWO}: Server OK" in message
    servers.down.add("two")
    with pytest.raises(settings.TestFailed, match="no server can be used"):
        asyncio.run(settings.test_ollama(values))

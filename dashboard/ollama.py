"""Which Ollama server to talk to: the configured one, or a fallback when it can't be used.

With fallback servers configured ([ollama] fallback_urls), each AI task (a report, a review or a
question, a backport attempt) starts by taking the first server that answers and has the model it
needs. The choice is remembered for a few minutes; a server that stops answering is forgotten
(``forget``), so the next task tries the others again. Without fallbacks nothing is probed.
"""

from __future__ import annotations

import time

import httpx

from dashboard import logs
from dashboard.config import OllamaConfig
from dashboard.sources import SourceError

PROBE_TIMEOUT = 5  # seconds per server
REMEMBER = 300  # seconds a choice is kept

_chosen: dict[tuple, tuple[str, float]] = {}


def has_model(names: list[str], model: str) -> bool:
    """Ollama lists "qwen3:8b" and "llama3:latest"; "llama3" means the latter."""
    return model in names or f"{model}:latest" in names or model.removesuffix(":latest") in names


async def server(cfg: OllamaConfig, model: str, transport: httpx.AsyncBaseTransport | None = None,
                 skip: set[str] | frozenset = frozenset()) -> str:
    """The URL to use for ``model``, leaving out ``skip`` (servers that failed during this task).
    Raises SourceError when no server can be used."""
    urls = [u for u in cfg.urls if u not in skip]
    if not urls:
        raise SourceError("Ollama: no other server to try (" + ", ".join(cfg.urls) + " failed)")
    if len(cfg.urls) == 1:
        return urls[0]
    key = (tuple(cfg.urls), model)
    hit = _chosen.get(key)
    if hit and hit[0] in urls and time.monotonic() - hit[1] < REMEMBER:
        return hit[0]
    problems = [f"{u} failed just now" for u in skip]
    for url in urls:
        try:
            async with httpx.AsyncClient(base_url=url, timeout=PROBE_TIMEOUT, transport=transport) as client:
                resp = await client.get("/api/tags")
        except httpx.TransportError as exc:
            problems.append(f"{url} can't be reached ({type(exc).__name__})")
            continue
        if resp.is_error:
            problems.append(f"{url} answered HTTP {resp.status_code}")
            continue
        try:
            names = [m.get("name", "") for m in resp.json().get("models", [])]
        except ValueError:
            problems.append(f"{url} didn't answer like Ollama")
            continue
        if model and not has_model(names, model):
            problems.append(f"{url} doesn't have {model}")
            continue
        _chosen[key] = (url, time.monotonic())
        if problems:
            logs.log.info("ollama: using %s (%s)", url, "; ".join(problems))
        return url
    raise SourceError("Ollama: no server can be used: " + "; ".join(problems))


def forget(cfg: OllamaConfig) -> None:
    """A server failed mid-task: choose again next time."""
    for key in [k for k in _chosen if k[0] == tuple(cfg.urls)]:
        del _chosen[key]


class Failover:
    """The server of one conversation (a review, a backport session). ``post`` goes to the current server;
    when it stops answering, the conversation (kept on our side) goes on with the next one."""

    def __init__(self, cfg: OllamaConfig, model: str, transport: httpx.AsyncBaseTransport | None = None,
                 log=lambda text: None):
        self.cfg = cfg
        self.model = model
        self.transport = transport
        self.log = log
        self.url = cfg.url
        self.failed: set[str] = set()

    async def start(self) -> str:
        """Choose the server at the start of a task (servers that failed earlier get another chance)."""
        self.failed = set()
        try:
            self.url = await server(self.cfg, self.model, self.transport)
        except SourceError as exc:
            raise RuntimeError(str(exc)) from None
        return self.url

    async def post(self, client: httpx.AsyncClient, path: str, body: dict) -> httpx.Response:
        while True:
            try:
                if str(client.base_url).rstrip("/") == self.url:
                    return await client.post(path, json=body)
                async with httpx.AsyncClient(base_url=self.url, timeout=client.timeout,
                                             transport=self.transport) as other:
                    return await other.post(path, json=body)
            except httpx.TransportError as exc:
                forget(self.cfg)
                self.failed.add(self.url)
                try:
                    following = await server(self.cfg, self.model, self.transport, skip=self.failed)
                except SourceError:
                    raise exc from None
                self.log(f"    ({self.url} stopped answering: {type(exc).__name__}; going on with {following})")
                self.url = following

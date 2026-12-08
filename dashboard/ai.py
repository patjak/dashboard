"""Let a model on an Ollama server write the per-item text of the weekly report.

The layout (header, [RED]/[YELLOW]/[GREEN] sections, "- [Bug 123] title"
lines, wrapping) and the ratings stay in code. The model is asked for one
item at a time and only writes that item's description, from the facts
collected for it, so a small local model can't break the format.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx

from dashboard import ollama
from dashboard.config import OllamaConfig
from dashboard.sources import SourceError

GLOSSARY = """\
Glossary: "Bug" and bsc# are SUSE Bugzilla bugs. "SR#" is an Open Build \
Service submit request; "submit to <project>" sends a package change \
there, and openSUSE:Factory is the Tumbleweed distribution. "Committed" \
is a package change in the Open Build Service. "needinfo" is a request \
for information on a bug. Kernel CVE fixes are backported to SUSE kernel \
branches (SL-16.0, SL-16.1, SLE15-SP7, fixes/linux-6.4, ...): "Pushed to \
for-next: <branch>" means the backport was submitted for that branch, \
"Merged into: <branch>" means it was accepted there. kernel-source commits \
are my changes to SUSE kernel branches: a commit adding a patch (its \
subject is the upstream patch's) is a backport; "blacklist.conf:" commits \
record upstream fixes deliberately not backported."""

SYSTEM_PROMPT = """\
You write the description of one item in an engineer's weekly work report \
for the SUSE Labs mailing list. Each item is printed as a heading line \
("- [Bug 1281143] <title>") followed by your description, so do not repeat \
the item id or title.

Write 1-3 short, factual sentences in past tense without a subject \
(no "I"), like: "Backported to fixes/linux-6.4 and SL-16.0." or \
"Updated to 2.42.6 and submitted to openSUSE:Factory, where it was accepted."

Rules:
- Use only the facts given. Do not invent versions, branches, causes, fixes \
or outcomes. Something debugged or investigated is not "fixed" or \
"resolved" unless the facts say so.
- Prefer the engineer's own notes and comments; they say what the work \
actually was. Read the comments for what was found, done, proposed or \
asked, and what the outcome was; don't retell the conversation. Activity \
lines are supporting evidence.
- Summarize instead of listing every event. Leave out request numbers \
unless they matter.
- Plain text only: no markdown, bullets or line breaks.

""" + GLOSSARY


class OllamaUnavailable(SourceError):
    """The server or model can't be used at all; no point trying further items."""


SCHEMA = {
    "type": "object",
    "properties": {"summary": {"type": "string"}},
    "required": ["summary"],
}


def item_prompt(ref: str, title: str, rating: str, activity: list[str], notes: list[str],
                context: list[str], comments: list[str] = (), kernel: list[str] = (),
                commits: list[str] = ()) -> str:
    parts = [f"Item: {f'[{ref}] ' if ref else ''}{title}".rstrip(), f"Report status: {rating}"]
    if notes:
        parts.append("My notes on the work this period:\n" + "\n".join(f"- {n}" for n in notes))
    if comments:
        parts.append("My comments on the item this period (oldest first):\n"
                     + "\n".join(f"- {c}" for c in comments))
    if kernel:
        parts.append("My kernel-source commits this period (patch subject [branch (for-next = pushed, "
                     "waiting to be merged; merged = in the branch)]):\n" + "\n".join(f"- {k}" for k in kernel))
    if commits:
        parts.append("My commits this period (subjects, oldest first):\n" + "\n".join(f"- {c}" for c in commits))
    if activity:
        parts.append("Recorded activity this period:\n" + "\n".join(f"- {a}" for a in activity))
    if context:
        parts.append("Background:\n" + "\n".join(f"- {c}" for c in context))
    return "\n\n".join(parts)


async def summarize(client: httpx.AsyncClient, cfg: OllamaConfig, prompt: str) -> str:
    body = {
        "model": cfg.model,
        "stream": False,
        # Thinking models (qwen3, gpt-oss, ...) would otherwise spend minutes reasoning.
        "think": False,
        "format": SCHEMA,
        "options": {"temperature": cfg.temperature},
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}],
    }
    try:
        resp = await client.post("/api/chat", json=body)
    except httpx.TransportError as exc:
        raise OllamaUnavailable(f"Ollama: cannot reach {client.base_url}: {exc}") from exc
    if resp.is_error:
        try:
            msg = resp.json().get("error", resp.status_code)
        except ValueError:
            msg = resp.status_code
        # 404 means the model isn't pulled on the server.
        raise (OllamaUnavailable if resp.status_code == 404 else SourceError)(f"Ollama: {msg}")
    try:
        summary = json.loads(resp.json()["message"]["content"])["summary"]
    except (KeyError, ValueError, TypeError) as exc:
        raise SourceError(f"Ollama: unexpected answer from {cfg.model}") from exc
    return " ".join(summary.split())


async def write_descriptions(
    cfg: OllamaConfig,
    items: list[tuple[str, str]],
    progress: Callable[[int, int], None] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,  # for tests
) -> tuple[dict[int, str], list[str]]:
    """Ask for a description per prompt. ``items`` is [(label, prompt)].

    Returns ({index: description}, errors). Items that fail keep their
    generated activity lines in the report. If a server can't be reached, the
    remaining items go to the next fallback server; with none left, they are skipped.
    """
    results: dict[int, str] = {}
    errors: list[str] = []
    failed: set[str] = set()
    pending = list(range(len(items)))
    while pending:
        # A server that stops answering is dropped; with fallbacks, the remaining items go to the next one.
        try:
            url = await ollama.server(cfg, cfg.model, transport, skip=failed)
        except SourceError as exc:
            errors.append(str(exc))
            break
        try:
            async with httpx.AsyncClient(base_url=url, timeout=cfg.timeout, transport=transport) as client:
                while pending:
                    i = pending[0]
                    label, prompt = items[i]
                    if progress:
                        progress(i, len(items))
                    try:
                        results[i] = await summarize(client, cfg, prompt)
                    except OllamaUnavailable:
                        raise
                    except SourceError as exc:
                        errors.append(f"{label}: {exc}")
                    pending.pop(0)
        except OllamaUnavailable as exc:
            ollama.forget(cfg)
            failed.add(url)
            if len(failed) >= len(cfg.urls):
                errors.append(str(exc))
                break
    return results, errors


# Changing the written report on request

REVISE_PROMPT = """\
You revise an engineer's weekly work report for the SUSE Labs mailing list. You get the report as it \
is now and a change the engineer asks for. Return the complete revised report, and nothing else: no \
introduction, no explanation, no code fences.

Rules:
- Make only the change asked for; leave everything else exactly as it is (the header line, the \
[RED]/[YELLOW]/[GREEN] sections, the "- [Bug 123] title" heading lines, the order of the items).
- Keep descriptions as plain text in past tense without a subject (no "I"), wrapped like the rest \
of the report (at most {width} characters per line, continuation lines indented like the others).
- Use only facts from the report itself and from the facts below. Never invent versions, branches, \
causes, fixes or outcomes. If the change asks for something the facts don't support, leave that part \
as it is.

""" + GLOSSARY.replace("{", "{{").replace("}", "}}")


def strip_fences(text: str) -> str:
    """Models like to wrap the answer in ``` despite being told not to."""
    lines = text.strip().splitlines()
    if len(lines) >= 2 and lines[0].startswith("```") and lines[-1].strip() == "```":
        lines = lines[1:-1]
    return "\n".join(lines).strip("\n") + "\n"


class Reviser:
    """A conversation about the report: each ``revise(report, request)`` returns the whole revised report.
    The report is sent as it is each time (with my own edits); earlier requests stay in the conversation."""

    def __init__(self, cfg: OllamaConfig, facts: str = "", width: int = 76,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.cfg = cfg
        self.transport = transport
        system = REVISE_PROMPT.format(width=width)
        system += ("\n\nThe facts collected for each item:\n\n" + facts) if facts.strip() else \
            "\n\nNo other facts are available: use only what the report says."
        self.messages = [{"role": "system", "content": system}]
        self.servers = ollama.Failover(cfg, cfg.model, transport)
        self.num_ctx = cfg.num_ctx

    async def revise(self, report: str, request: str) -> str:
        await self.servers.start()
        question = {"role": "user", "content": f"The report as it is now:\n\n{report.rstrip()}\n\n"
                                               f"The change I want: {request.strip()}"}
        async with httpx.AsyncClient(base_url=self.servers.url, timeout=self.cfg.timeout,
                                     transport=self.transport) as client:
            try:
                if not self.num_ctx:  # the model's own maximum, as the backport assistant uses it
                    resp = await self.servers.post(client, "/api/show", {"model": self.cfg.model})
                    info = resp.json().get("model_info", {}) if resp.is_success else {}
                    self.num_ctx = next((int(v) for k, v in info.items() if k.endswith(".context_length")), 32768)
                resp = await self.servers.post(client, "/api/chat", {
                    "model": self.cfg.model, "stream": False, "think": False,
                    "options": {"temperature": self.cfg.temperature, "num_ctx": self.num_ctx},
                    "messages": [*self.messages, question]})
            except httpx.TransportError as exc:
                raise SourceError(f"Ollama: cannot reach {self.servers.url}: {exc}") from exc
        if resp.is_error:
            try:
                msg = resp.json().get("error", resp.status_code)
            except ValueError:
                msg = resp.status_code
            raise SourceError(f"Ollama: {msg}")
        try:
            answer = strip_fences(resp.json()["message"]["content"])
        except (KeyError, ValueError, TypeError) as exc:
            raise SourceError(f"Ollama: unexpected answer from {self.cfg.model}") from exc
        if not answer.strip():
            raise SourceError(f"{self.cfg.model} returned an empty report; nothing changed")
        # Later requests see this one and its answer (the report itself is sent fresh each time).
        self.messages += [{"role": "user", "content": f"The change I want: {request.strip()}"},
                          {"role": "assistant", "content": "(revised the report as asked)"}]
        return answer

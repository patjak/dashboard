"""AI review of what the viewer shows: an upstream kernel commit (CVE, git-fix) or a GitHub issue/PR.

One Ollama conversation per review (the backport model, its thinking and timeout settings). For
kernel commits the model can look at the code in the upstream clone, read-only, at the commit and
just before it. Afterwards the engineer can ask follow-up questions in the same conversation.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from dashboard import ollama
from dashboard.config import OllamaConfig
from dashboard.sources import kill_tree

KERNEL_PROMPT = """\
You review an upstream Linux kernel commit for a SUSE kernel engineer, who decides whether and how to \
backport it to SUSE kernel branches (older kernels with many patches on top).

Write the review in Markdown, concise, with these parts:
1. **What it fixes**: the bug, how it is triggered and its impact (for a CVE: how serious it is in practice).
2. **How**: what the change does.
3. **Correctness**: does it look right and complete? Missing pieces, follow-up fixes, prerequisites.
4. **Backporting**: what is likely to conflict or differ on older kernels, which other commits it depends on, \
what to check after applying it.

Look at the code with the tools when the diff alone doesn't tell (callers, locking, the structures involved). \
Say what you are unsure about instead of guessing; never invent commits, functions or behaviour."""

PR_PROMPT = """\
You review a GitHub pull request for its maintainer. Write the review in Markdown, concise:
1. **Summary**: what the change does and why.
2. **Problems**: bugs, missing error handling, races, compatibility or style issues, with file and line.
3. **Verdict**: merge, merge after changes, or not, and why.
4. **Reply**: a short, friendly comment the maintainer could post.
Use only what the pull request shows; say what you can't judge from it."""

ISSUE_PROMPT = """\
You help the maintainer of a GitHub project with an issue. Write in Markdown, concise:
1. **Summary**: the problem as reported, with the relevant details (hardware, versions, logs).
2. **Likely cause**: what the reports and logs point to, and how sure that is.
3. **Missing**: information that would help, if any.
4. **Next steps** and a short, friendly reply the maintainer could post.
Use only what the issue shows; don't invent."""

GIT_PROMPT = """\
You review the work in a local git repository for its author: its status, the uncommitted changes and \
the latest commits. Write in Markdown, concise:
1. **Summary**: what the uncommitted changes (and the recent commits) do.
2. **Problems**: bugs, leftovers (debug code, TODOs), missing error handling or tests, with file and line.
3. **Before committing**: what to fix or check, and a suggested commit message for the uncommitted changes.
Use only what is shown; say what you can't judge from it."""

TEXT_LIMIT = 120_000  # characters of the viewed text sent along (a huge diff is cut)
READ_LIMIT = 300  # lines per read_file
LOOKUPS = 15  # tool calls for the review; follow-up questions get a few more each


@dataclass
class Subject:
    """What is reviewed: ``kind`` is "kernel", "pr" or "issue"; ``sha`` (kernel) enables the code tools."""

    kind: str
    title: str
    text: str
    background: list[str] = field(default_factory=list)
    sha: str = ""
    linux: Path | None = None


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": required}}}


_AT = {"type": "string", "enum": ["fix", "before"], "description": "fix: with the commit; before: its parent"}
TOOLS = [
    _tool("read_file", f"Lines of a file in the kernel tree, numbered (at most {READ_LIMIT}).",
          {"path": {"type": "string"}, "start": {"type": "integer"}, "end": {"type": "integer"}, "at": _AT},
          ["path"]),
    _tool("grep", "Search the kernel tree (extended regex): file:line:text, up to 60 hits.",
          {"pattern": {"type": "string"}, "path": {"type": "string", "description": "a directory or file; empty: all"},
           "at": _AT}, ["pattern"]),
    _tool("show_commit", "An upstream commit's message and diff (e.g. one named in Fixes:).",
          {"commit": {"type": "string"}}, ["commit"]),
    _tool("file_history", "The latest commits that changed a file, up to the reviewed commit.",
          {"path": {"type": "string"}, "limit": {"type": "integer"}}, ["path"]),
]


class UpstreamTools:
    """Read-only lookups in the upstream clone, around the reviewed commit."""

    def __init__(self, linux: Path, sha: str):
        self.linux = linux
        self.sha = sha

    async def git(self, *args: str, timeout: float = 60) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            "git", "-C", str(self.linux), *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, start_new_session=True)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            kill_tree(proc)
            if isinstance(exc, asyncio.CancelledError):
                raise
            return 124, "timed out"
        return proc.returncode, out.decode(errors="replace")

    def rev(self, at: str) -> str:
        return f"{self.sha}^" if at == "before" else self.sha

    @staticmethod
    def path(value) -> str:
        path = str(value or "").strip().lstrip("/")
        if ".." in Path(path).parts or path.startswith("-"):
            raise ValueError(f"bad path {value!r}")
        return path

    async def run(self, name: str, args: dict) -> str:
        try:
            if name == "read_file":
                path = self.path(args.get("path"))
                code, out = await self.git("show", f"{self.rev(args.get('at', 'fix'))}:{path}")
                if code != 0:
                    return f"{path} doesn't exist there"
                lines = out.splitlines()
                start = max(1, int(args.get("start") or 1))
                end = min(len(lines), int(args.get("end") or start + 199), start + READ_LIMIT - 1)
                return "\n".join(f"{n}: {lines[n - 1]}" for n in range(start, end + 1)) or "(no such lines)"
            if name == "grep":
                pattern = str(args.get("pattern") or "")
                if not pattern:
                    return "an empty pattern"
                paths = [self.path(args["path"])] if args.get("path") else []
                code, out = await self.git("grep", "-n", "-E", "-e", pattern, self.rev(args.get("at", "fix")),
                                           "--", *paths)
                hits = [line.split(":", 1)[1] for line in out.splitlines() if ":" in line]
                return "\n".join(hits[:60]) + (f"\n… {len(hits) - 60} more" if len(hits) > 60 else "") if hits \
                    else "no hits"
            if name == "show_commit":
                commit = str(args.get("commit") or "")
                if not re.fullmatch(r"[0-9a-fA-F]{7,40}", commit):
                    return "give a commit id (hex)"
                code, out = await self.git("show", "--stat", "--patch", "--format=fuller", commit)
                lines = out.splitlines()
                return "\n".join(lines[:400]) + (f"\n… {len(lines) - 400} more lines" if len(lines) > 400 else "") \
                    if code == 0 else f"no commit {commit}"
            if name == "file_history":
                path = self.path(args.get("path"))
                limit = max(1, min(int(args.get("limit") or 15), 50))
                code, out = await self.git("log", "--oneline", "--no-decorate", f"-{limit}", self.sha, "--", path)
                return out.strip() or "no commits"
        except (ValueError, TypeError) as exc:
            return f"error: {exc}"
        return f"no tool {name}"


def first_message(subject: Subject) -> str:
    text = subject.text
    if len(text) > TEXT_LIMIT:
        text = text[:TEXT_LIMIT] + f"\n[… {len(subject.text) - TEXT_LIMIT} more characters cut]"
    parts = [f"Review this: {subject.title}"]
    if subject.background:
        parts.append("Background from the engineer's dashboard:\n" + "\n".join(f"- {b}" for b in subject.background))
    parts.append(text)
    return "\n\n".join(parts)


class Review:
    """The conversation; ``log(text)`` shows progress (lookups) while the model works."""

    def __init__(self, cfg: OllamaConfig, subject: Subject, log: Callable[[str], None] = lambda text: None,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.cfg = cfg
        self.subject = subject
        self.log = log
        self.transport = transport
        system = {"kernel": KERNEL_PROMPT, "pr": PR_PROMPT, "git": GIT_PROMPT}.get(subject.kind, ISSUE_PROMPT)
        self.messages = [{"role": "system", "content": system}, {"role": "user", "content": first_message(subject)}]
        self.tools = UpstreamTools(subject.linux, subject.sha) if subject.sha and subject.linux else None
        self.num_ctx = 0
        self.can_think = True
        self.can_use_tools = True
        self.servers = ollama.Failover(cfg, cfg.assistant_model, transport, log)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.servers.url, timeout=self.cfg.backport_timeout,
                                 transport=self.transport)

    async def inspect(self, client: httpx.AsyncClient) -> None:
        try:
            resp = await self.servers.post(client, "/api/show", {"model": self.cfg.assistant_model})
        except httpx.TransportError as exc:
            raise RuntimeError(f"Ollama: cannot reach {self.servers.url}: {exc}") from exc
        if resp.status_code == 404:
            raise RuntimeError(f"Ollama has no model {self.cfg.assistant_model}; pull it first")
        data = resp.json() if resp.is_success else {}
        caps = data.get("capabilities")
        self.can_think = caps is None or "thinking" in caps
        self.can_use_tools = caps is None or "tools" in caps
        info = data.get("model_info", {})
        self.num_ctx = self.cfg.num_ctx or next((int(v) for k, v in info.items() if k.endswith(".context_length")),
                                                32768)

    async def chat(self, client: httpx.AsyncClient, tools: list[dict]) -> dict:
        think = self.cfg.backport_think.strip().lower()
        body = {"model": self.cfg.assistant_model, "messages": self.messages, "stream": False,
                "think": False if not self.can_think or think in ("", "off", "false", "no") else think,
                "options": {"num_ctx": self.num_ctx, "temperature": self.cfg.temperature}}
        if tools:
            body["tools"] = tools
        try:
            resp = await self.servers.post(client, "/api/chat", body)
        except httpx.TransportError as exc:
            raise RuntimeError(f"Ollama: cannot reach {self.servers.url}: {exc}") from exc
        if resp.is_error:
            try:
                msg = resp.json().get("error", resp.status_code)
            except ValueError:
                msg = resp.status_code
            raise RuntimeError(f"Ollama: {msg}")
        return resp.json()["message"]

    async def converse(self, budget: int) -> str:
        used = 0
        await self.servers.start()
        async with self.client() as client:
            if not self.num_ctx:
                await self.inspect(client)
            while True:
                tools = TOOLS if self.tools and self.can_use_tools and used < budget else []
                msg = await self.chat(client, tools)
                calls = msg.get("tool_calls") or []
                self.messages.append({"role": "assistant", "content": msg.get("content", ""),
                                      **({"tool_calls": calls} if calls else {})})
                if not calls:
                    return (msg.get("content") or "").strip() or "(no answer)"
                for call in calls:
                    name = call["function"]["name"]
                    args = call["function"].get("arguments") or {}
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except ValueError:
                            args = {}
                    if used >= budget or not self.tools:
                        result = "No more lookups; write the answer with what you have."
                    else:
                        used += 1
                        self.log(f"looking up: {name}({', '.join(f'{k}={v}' for k, v in args.items())[:100]})")
                        result = await self.tools.run(name, args if isinstance(args, dict) else {})
                    self.messages.append({"role": "tool", "content": result, "tool_name": name})

    async def start(self) -> str:
        return await self.converse(LOOKUPS)

    async def ask(self, question: str) -> str:
        self.messages.append({"role": "user", "content": question})
        return await self.converse(5)

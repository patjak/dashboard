"""Help with upstream patches that don't apply: prerequisites first, then a model.

Step 1 needs no model: for every failed hunk, find the upstream commits (between
the base kernel and the fix) that added lines the hunk expects but the SUSE tree
lacks. Backporting those first is usually the right fix.

Step 2 lets a model on Ollama adapt the failed hunks. It works through
read-only code tools (functions, symbols, line ranges, struct definitions,
upstream history, commits, SUSE patches per file) instead of whole files, and
answers with exact old/new text edits. The code here applies those edits to
the files as they are after the hunks that did apply, rebuilds the patch with
diff(1), and the caller checks it with sequence-patch and a compile. Nothing
is committed without the user.
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from dashboard import ollama
from dashboard.backport import run
from dashboard.config import OllamaConfig

RESULT_LIMIT = 8000  # characters per tool result
READ_LIMIT = 200  # lines per read_lines


# Patches

@dataclass
class FilePatch:
    path: str
    text: str  # this file's part of the diff, from "diff --git" on
    hunks: list[str] = field(default_factory=list)  # each starting with "@@"
    new: bool = False


def split_patch(text: str) -> tuple[str, list[FilePatch]]:
    """(header up to the diffs, per-file diffs) of a git format-patch file."""
    parts = re.split(r"(?m)^(?=diff --git )", text)
    header, files = parts[0], []
    for part in parts[1:]:
        m = re.match(r"diff --git a/(\S+) b/(\S+)", part)
        body = re.split(r"(?m)^-- \n", part)[0]  # drop the "-- \n2.x" signature
        hunks = re.split(r"(?m)^(?=@@ )", body)[1:]
        files.append(FilePatch(m.group(2), body, hunks, new="\nnew file mode" in part.split("@@", 1)[0]))
    return header, files


def failed_hunks(report: list[str]) -> dict[str, set[int]]:
    """{file: {hunk numbers}} from rapidquilt's or patch(1)'s report."""
    out: dict[str, set[int]] = {}
    current = None
    for line in report:
        # rapidquilt: "File X FAILED"; patch(1): "checking file X" (dry run) or "patching file X"
        if m := re.match(r"\s*(?:File (\S+) FAILED|(?:checking|patching) file '?([^'\s]+)'?)", line):
            current = m.group(1) or m.group(2)
        elif current and (m := re.match(r"\s*Hunk #(\d+)(?::)? FAILED", line)):
            out.setdefault(current, set()).add(int(m.group(1)))
    return out


def hunk_expected_lines(hunk: str) -> list[str]:
    """Lines a hunk expects to find (context and removed lines), without the prefix."""
    return [line[1:] for line in hunk.splitlines()[1:] if line[:1] in (" ", "-")]


# The trees the model can read

@dataclass
class Workspace:
    """Files as the adapted patch would see them, plus the upstream side.

    ``base`` is the expanded SUSE tree with everything before the new patch.
    ``work/a`` holds the patch's files from it, ``work/b`` the same files with
    the hunks that applied already applied. Edits from the model apply to b.
    """

    base: Path
    work: Path
    linux: Path
    fix: str
    base_version: str  # e.g. "6.12"
    worktree: Path
    files: list[FilePatch]
    failed: dict[str, set[int]]
    patch_output: str = ""

    @property
    def a(self) -> Path:
        return self.work / "a"

    @property
    def b(self) -> Path:
        return self.work / "b"


async def prepare_workspace(base: Path, work: Path, linux: Path, fix: str, base_version: str, worktree: Path,
                            patch_text: str, report: list[str]) -> Workspace:
    _, files = split_patch(patch_text)
    shutil.rmtree(work, ignore_errors=True)
    for side in ("a", "b"):
        for f in files:
            src = base / f.path
            dst = work / side / f.path
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.exists():
                shutil.copyfile(src, dst)
    patch_file = work / "upstream.patch"
    patch_file.write_text(patch_text)
    # Apply what applies; drop the rejects (the model works on those).
    _, out = await run(work / "b", "patch", "-p1", "--force", "--no-backup-if-mismatch", "--reject-file=-",
                       "-i", str(patch_file))
    # patch(1) on copies of the very same files is complete and exact; the report shown to the
    # user is capped, so it only fills in if patch(1) said nothing.
    ws = Workspace(base, work, linux, fix, base_version, worktree, files, failed_hunks(out.splitlines()), out)
    if not ws.failed:
        ws.failed = failed_hunks(report)
    return ws


# Step 1: prerequisites

@dataclass
class Prerequisite:
    sha: str
    subject: str
    status: str  # missing, backported, blacklisted
    because: str  # "expects: <line>" or "uses <identifier>"


# C keywords and kernel basics that are everywhere; never worth looking up.
COMMON_WORDS = set("""
auto break case char const continue default do double else enum extern float for goto if inline int long
register restrict return short signed sizeof static struct switch typedef union unsigned void volatile while
bool true false NULL u8 u16 u32 u64 s8 s16 s32 s64 __u8 __u16 __u32 __u64 __le16 __le32 __le64 __be16
__be32 __be64 size_t ssize_t loff_t typeof __user __iomem __rcu __init __exit __maybe_unused likely unlikely
EINVAL ENOMEM EFAULT ENODEV ENOENT EBUSY EIO EAGAIN EPERM EOPNOTSUPP ETIMEDOUT ENOSPC ERANGE ENXIO EEXIST
GFP_KERNEL GFP_ATOMIC IS_ERR PTR_ERR ERR_PTR WARN_ON BUG_ON min max min_t max_t kfree kzalloc kmalloc
memcpy memset strcmp strlen sprintf snprintf pr_err pr_warn pr_info pr_debug dev_err dev_warn dev_info
dev_dbg BIT GENMASK ARRAY_SIZE container_of list_for_each_entry mutex_lock mutex_unlock spin_lock
spin_unlock READ_ONCE WRITE_ONCE""".split())

CALL_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
MEMBER_RE = re.compile(r"(?:->|\.)([A-Za-z_]\w*)\b")
CAPS_RE = re.compile(r"\b([A-Z][A-Z0-9_]{2,})\b")
TAG_RE = re.compile(r"\b(?:struct|union|enum)\s+([A-Za-z_]\w*)")
DEFINES_RE = re.compile(r"^(?:#define\s+(\w+)|(?:struct|union|enum)\s+(\w+)\s*\{|[A-Za-z_][^=;(]*?\b(\w+)\s*\()")


def added_identifiers(files: list[FilePatch]) -> set[str]:
    """Things the patch's added lines use from elsewhere: called functions, struct members,
    macros/enum constants and struct/union/enum names, minus what the patch defines itself.

    Names that also occur in the patch's context lines are kept on purpose: for a failing
    patch, those lines are exactly what the SUSE tree may lack. The tree search decides.
    """
    used, defined = set(), set()
    for f in files:
        for hunk in f.hunks:
            for line in hunk.splitlines()[1:]:
                kind, code = line[:1], line[1:]
                code = re.sub(r'"(?:[^"\\]|\\.)*"', '""', code.split("//")[0])  # no strings or comments
                if code.lstrip().startswith(("*", "/*")):
                    continue
                if kind == "+":
                    for regex in (CALL_RE, MEMBER_RE, CAPS_RE, TAG_RE):
                        used.update(regex.findall(code))
                    if m := DEFINES_RE.match(code):
                        defined.update(g for g in m.groups() if g)
                    # enum constants and macro values the patch adds itself
                    if m := re.match(r"\s*([A-Z][A-Z0-9_]{2,})\s*(?:=|,|$)", code):
                        defined.add(m.group(1))
    return {name for name in used - defined - COMMON_WORDS if not name.startswith("__builtin")}


async def missing_identifiers(ws: Workspace, names: set[str]) -> list[str]:
    """Of ``names``, those that occur nowhere in the SUSE tree (as it is before the patch)."""
    if not names:
        return []
    remaining = set(names)
    near = sorted({str(Path(f.path).parent) for f in ws.files} | {"include"})
    for paths in (near, ["."]):
        if not remaining:
            break
        pattern = "|".join(sorted(remaining))
        code, out = await run(ws.base, "git", "grep", "--no-index", "-h", "-o", "-w", "-I", "-E", pattern,
                              "--", *paths, timeout=300)
        remaining -= set(out.split()) if code == 0 else set()
    return sorted(remaining)


async def commits_adding(ws: Workspace, name: str, limit: int = 3) -> list[str]:
    """Upstream commits since the base kernel that added ``name`` (where upstream has it at the fix's parent)."""
    near = sorted({str(Path(f.path).parent) for f in ws.files} | {"include"})
    code, out = await run(ws.linux, "git", "grep", "-l", "-w", name, f"{ws.fix}^", "--", *near, timeout=120)
    files = [line.split(":", 1)[1] for line in out.splitlines()] if code == 0 else []
    if not files:
        return []
    code, out = await run(ws.linux, "git", "log", "--format=%H", f"-S{name}", f"v{ws.base_version}..{ws.fix}^",
                          "--", *files[:20], timeout=300)
    found = []
    for sha in out.split() if code == 0 else []:
        _, diff = await run(ws.linux, "git", "show", "--format=", sha, "--", *files[:20])
        if any(d.startswith("+") and re.search(rf"\b{re.escape(name)}\b", d) for d in diff.splitlines()):
            found.append(sha)
    return found[-limit:]  # git log is newest first; keep the earliest additions


async def find_prerequisites(ws: Workspace, backported: set[str], blacklisted: set[str],
                             per_hunk: int = 6, max_identifiers: int = 15,
                             log=None) -> list[Prerequisite]:
    """Upstream commits between the base kernel and the fix that the patch likely needs.

    Two kinds of evidence: lines a failed hunk expects that SUSE lacks, and identifiers the
    added lines use (functions, members, macros, types) that don't exist in the SUSE tree.
    """
    found: dict[str, Prerequisite] = {}
    rev_range = f"v{ws.base_version}..{ws.fix}^"

    async def add(sha: str, because: str) -> None:
        if sha in found:
            return
        subject = (await run(ws.linux, "git", "log", "-1", "--format=%s", sha))[1].strip()
        status = "backported" if sha in backported else "blacklisted" if sha in blacklisted else "missing"
        found[sha] = Prerequisite(sha, subject, status, because)

    for f in ws.files:
        numbers = ws.failed.get(f.path, set())
        if not numbers:
            continue
        current = (ws.a / f.path).read_text(errors="replace").splitlines() if (ws.a / f.path).exists() else []
        have = {line.rstrip() for line in current}
        for n in sorted(numbers):
            if n > len(f.hunks):
                continue
            missing = [line for line in hunk_expected_lines(f.hunks[n - 1])
                       if len(line.strip()) >= 10 and line.rstrip() not in have]
            for line in missing[:per_hunk]:
                code, out = await run(ws.linux, "git", "log", "--format=%H", f"-S{line.strip()}", rev_range,
                                      "--", f.path, timeout=120)
                for sha in out.split() if code == 0 else []:
                    if sha in found:
                        continue
                    _, diff = await run(ws.linux, "git", "show", "--format=", sha, "--", f.path)
                    if not any(d.startswith("+") and d[1:].strip() == line.strip() for d in diff.splitlines()):
                        continue  # it removed or moved the line, not added it
                    await add(sha, f"expects: {line.strip()}")

    names = added_identifiers(ws.files)
    missing_names = await missing_identifiers(ws, names)
    if missing_names and log:
        log(f"    uses what SUSE doesn't have: {', '.join(missing_names[:max_identifiers])}"
            + (" …" if len(missing_names) > max_identifiers else ""), "yellow")
    for name in missing_names[:max_identifiers]:
        for sha in await commits_adding(ws, name):
            await add(sha, f"uses {name}")

    if not found:
        return []
    # Oldest first: the order to backport them in.
    _, order = await run(ws.linux, "git", "log", "--no-walk", "--date-order", "--reverse", "--format=%H", *found)
    ranked = [found[s] for s in order.split() if s in found]
    return ranked + [p for s, p in found.items() if p not in ranked]


# Step 2: the code tools

TREES = {
    "suse": "the SUSE tree the backport must apply to. Files this patch touches already contain the hunks "
            "that applied; your edits apply to exactly that text.",
    "upstream_before": "upstream Linux just before the fix",
    "upstream_fix": "upstream Linux with the fix",
}


def _cap(text: str, hint: str = "") -> str:
    if len(text) <= RESULT_LIMIT:
        return text or "(nothing found)"
    return text[:RESULT_LIMIT] + f"\n… [truncated at {RESULT_LIMIT} characters{'; ' + hint if hint else ''}]"


def _number(text: str, start: int = 1) -> str:
    return "\n".join(f"{n:5}  {line}" for n, line in enumerate(text.splitlines(), start))


class CodeTools:
    def __init__(self, ws: Workspace, backported: set[str], blacklisted: set[str]):
        self.ws = ws
        self.backported = backported
        self.blacklisted = blacklisted
        self.overlay = {f.path for f in ws.files}

    def _rev(self, tree: str) -> str:
        return {"upstream_before": f"{self.ws.fix}^", "upstream_fix": self.ws.fix}[tree]

    def _safe(self, path: str) -> str:
        path = path.strip().lstrip("/")
        if not path or ".." in Path(path).parts:
            raise ValueError(f"bad path {path!r}")
        return path

    async def _file(self, tree: str, path: str) -> str:
        path = self._safe(path)
        if tree == "suse":
            local = (self.ws.b if path in self.overlay else self.ws.base) / path
            if not local.exists():
                raise ValueError(f"{path} does not exist in the SUSE tree")
            return local.read_text(errors="replace")
        code, out = await run(self.ws.linux, "git", "show", f"{self._rev(tree)}:{path}")
        if code != 0:
            raise ValueError(f"{path} does not exist in {tree}")
        return out

    async def _grep(self, tree: str, args: list[str], paths: list[str]) -> str:
        if tree == "suse":
            out = []
            for root, inside in ((self.ws.b, True), (self.ws.base, False)):
                if inside and not any((root / p).exists() for p in paths or ["."]):
                    continue
                code, text = await run(root, "git", "grep", "--no-index", *args, "--", *(paths or ["."]))
                for line in text.splitlines() if code == 0 else []:
                    # The overlay copy wins for the patch's own files (lines are "path:n:" or, as
                    # function context, "path-n-"; paths may contain '-' themselves).
                    if inside or not any(line.startswith((f"{p}:", f"{p}-")) for p in self.overlay):
                        out.append(line)
            return "\n".join(out)
        code, text = await run(self.ws.linux, "git", "grep", *args, self._rev(tree), "--", *(paths or ["."]))
        prefix = f"{self._rev(tree)}:"
        return "\n".join(line[len(prefix):] if line.startswith(prefix) else line for line in text.splitlines())

    def _dirs(self) -> list[str]:
        return sorted({str(Path(f.path).parent) for f in self.ws.files})

    async def get_function(self, tree: str, file: str, name: str) -> str:
        if not re.fullmatch(r"\w+", name):
            raise ValueError("name must be a C identifier")
        # Definitions start in column 0 in kernel style; calls are indented. POSIX classes:
        # git grep -E doesn't know \t or \s inside brackets.
        out = await self._grep(tree, ["-n", "-W", "-E", rf"^[^[:space:]#].*\b{name}[[:space:]]*\("],
                               [self._safe(file)])
        return _cap(out, "use read_lines for the rest")

    async def find_symbol(self, tree: str, name: str, scope: str = "near") -> str:
        if not re.fullmatch(r"\w+", name):
            raise ValueError("name must be a C identifier")
        paths = self._dirs() if scope == "near" else []
        out = await self._grep(tree, ["-n", "-w", "-I", "-e", name], paths)
        lines = out.splitlines()
        if not lines and scope == "near":
            return await self.find_symbol(tree, name, "all")
        more = f"\n… {len(lines) - 40} more matches" if len(lines) > 40 else ""
        return _cap("\n".join(lines[:40]) + more)

    async def read_lines(self, tree: str, file: str, start: int, end: int) -> str:
        start, end = max(1, int(start)), int(end)
        end = min(end, start + READ_LIMIT - 1)
        lines = (await self._file(tree, file)).splitlines()
        return _cap(_number("\n".join(lines[start - 1:end]), start) + f"\n[{file} has {len(lines)} lines]")

    async def get_definition(self, tree: str, name: str) -> str:
        if not re.fullmatch(r"\w+", name):
            raise ValueError("name must be a C identifier")
        pattern = (rf"^((struct|union|enum)[[:space:]]+{name}[[:space:]]*\{{|#define[[:space:]]+{name}\b"
                   rf"|typedef\b.*\b{name}[[:space:]]*;)")
        out = await self._grep(tree, ["-n", "-W", "-E", pattern], self._dirs() + ["include"])
        if not out.strip():
            out = await self._grep(tree, ["-n", "-W", "-E", pattern], [])
        return _cap(out)

    async def history(self, file: str, function: str = "") -> str:
        file = self._safe(file)
        rev_range = f"v{self.ws.base_version}..{self.ws.fix}^"
        if function:
            if not re.fullmatch(r"\w+", function):
                raise ValueError("function must be a C identifier")
            code, out = await run(self.ws.linux, "git", "log", "--no-patch", "--format=%H %ad %s", "--date=short",
                                  f"-L:{function}:{file}", rev_range, timeout=300)
        else:
            code, out = await run(self.ws.linux, "git", "log", "--format=%H %ad %s", "--date=short", rev_range,
                                  "--", file, timeout=300)
        rows = []
        for line in out.splitlines():
            sha = line.split(" ", 1)[0]
            if len(sha) == 40:
                mark = "backported" if sha in self.backported else "blacklisted" if sha in self.blacklisted \
                    else "NOT in the SUSE tree"
                rows.append(f"{sha[:12]} [{mark}] {line[41:]}")
        if not rows:
            return f"No upstream commits changed {function or file} between v{self.ws.base_version} and the fix."
        return _cap("\n".join(rows[:60]) + (f"\n… {len(rows) - 60} more" if len(rows) > 60 else ""))

    async def show_commit(self, sha: str) -> str:
        if not re.fullmatch(r"[0-9a-f]{7,40}", sha):
            raise ValueError("sha must be a hex commit id")
        code, out = await run(self.ws.linux, "git", "show", "--stat", "-p", "--format=commit %H%n%s%n%n%b", sha)
        if code != 0:
            raise ValueError(f"unknown commit {sha}")
        full = out.split()[1]
        mark = "backported" if full in self.backported else "blacklisted" if full in self.blacklisted \
            else "NOT in the SUSE tree"
        return _cap(f"[{mark}]\n{out}", "the diff is cut; use the trees to read code")

    async def suse_patches_for(self, file: str) -> str:
        file = self._safe(file)
        code, out = await run(self.ws.worktree, "git", "grep", "-l", "-F", f"+++ b/{file}", "--", "patches.*")
        touching = set(out.split()) if code == 0 else set()
        series = (self.ws.worktree / "series.conf").read_text().split()
        ordered = [p for p in series if p in touching]
        rows = []
        for p in ordered[-40:]:
            text = (self.ws.worktree / p).read_text(errors="replace")
            m = re.search(r"^Subject: (.*)", text, re.M)
            g = re.search(r"^Git-commit: *([0-9a-f]{12})", text, re.M)
            rows.append(f"{p}  {g.group(1) if g else 'no Git-commit':12}  {m.group(1) if m else ''}")
        head = f"{len(ordered)} SUSE patches touch {file}" + (", the last 40:" if len(ordered) > 40 else ":")
        return _cap("\n".join([head, *rows]) if rows else f"No SUSE patch touches {file}.")

    async def show_suse_patch(self, name: str, file: str = "") -> str:
        """A SUSE patch from the series (header and diff), optionally only its part for one file."""
        name = self._safe(name)
        candidates = [name] if name.startswith("patches.") else \
            [f"{d.name}/{name}" for d in sorted(self.ws.worktree.glob("patches.*")) if d.is_dir()]
        path = next((self.ws.worktree / c for c in candidates if (self.ws.worktree / c).is_file()), None)
        if path is None or not path.resolve().is_relative_to(self.ws.worktree.resolve()):
            raise ValueError(f"no SUSE patch {name}; suse_patches_for lists the ones touching a file")
        text = path.read_text(errors="replace")
        if file:
            file = self._safe(file)
            header, parts = split_patch(text)
            wanted = [p.text for p in parts if p.path == file]
            if not wanted:
                raise ValueError(f"{name} doesn't touch {file}; it touches {', '.join(p.path for p in parts)}")
            text = header.split("\n---\n", 1)[0] + "\n---\n" + "".join(wanted)
        return _cap(text, "pass file= to see only one file's part")

    async def call(self, name: str, args: dict) -> str:
        fn = {"get_function": self.get_function, "find_symbol": self.find_symbol, "read_lines": self.read_lines,
              "get_definition": self.get_definition, "history": self.history, "show_commit": self.show_commit,
              "suse_patches_for": self.suse_patches_for, "show_suse_patch": self.show_suse_patch}.get(name)
        if fn is None:
            return f"error: no tool {name}"
        try:
            return await fn(**args)
        except TypeError as exc:
            return f"error: bad arguments for {name}: {exc}"
        except ValueError as exc:
            return f"error: {exc}"


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required}}}


TREE_ARG = {"type": "string", "enum": list(TREES), "description": "; ".join(f"{k}: {v}" for k, v in TREES.items())}
EDIT = {"type": "object", "properties": {
    "file": {"type": "string", "description": "path in the tree; usually a file the patch touches, but others "
                                              "and new files are allowed when needed"},
    "old": {"type": "string", "description": "exact text from the file in the suse tree, whole lines, including "
                                             "indentation; must occur exactly once. Empty only to create a new "
                                             "file"},
    "new": {"type": "string", "description": "the replacement text"},
    "why": {"type": "string", "description": "one sentence: what this does and why it differs from upstream"},
}, "required": ["file", "old", "new", "why"]}

TOOLS = [
    _tool("get_function", "The whole definition of a C function, with line numbers.",
          {"tree": TREE_ARG, "file": {"type": "string"}, "name": {"type": "string"}}, ["tree", "file", "name"]),
    _tool("find_symbol", "Where an identifier is defined or used (file:line:text, up to 40 hits). Searches the "
          "patch's directories first, then everything.",
          {"tree": TREE_ARG, "name": {"type": "string"},
           "scope": {"type": "string", "enum": ["near", "all"]}}, ["tree", "name"]),
    _tool("read_lines", f"Lines start..end of a file (at most {READ_LIMIT}), numbered.",
          {"tree": TREE_ARG, "file": {"type": "string"}, "start": {"type": "integer"}, "end": {"type": "integer"}},
          ["tree", "file", "start", "end"]),
    _tool("get_definition", "A struct, union or enum definition, a #define or a typedef.",
          {"tree": TREE_ARG, "name": {"type": "string"}}, ["tree", "name"]),
    _tool("history", "Upstream commits between the SUSE base kernel and the fix that changed a file, or one "
          "function in it, each marked backported / blacklisted / NOT in the SUSE tree. Missing ones often "
          "explain why the patch doesn't apply.",
          {"file": {"type": "string"}, "function": {"type": "string"}}, ["file"]),
    _tool("show_commit", "An upstream commit's message and diff, and whether SUSE has it.",
          {"sha": {"type": "string"}}, ["sha"]),
    _tool("suse_patches_for", "SUSE patches in the series that touch a file, in series order, with their upstream "
          "commit and subject. Explains why SUSE code differs from upstream. Read one with show_suse_patch.",
          {"file": {"type": "string"}}, ["file"]),
    _tool("show_suse_patch", "Read a SUSE patch from the series (its description and diff), e.g. one listed by "
          "suse_patches_for. The patches are not files in the trees; this is how to see what SUSE changed. "
          "Pass file= to get only that file's part of a big patch.",
          {"name": {"type": "string", "description": "e.g. patches.suse/foo.patch or just foo.patch"},
           "file": {"type": "string", "description": "optional: only this file's part"}}, ["name"]),
    _tool("propose_edits", "Finish: the edits that make the failed hunks' change on the suse tree, the failed "
          "hunks you leave out on purpose, and a one-line note for the patch description. Every failed hunk must "
          "be covered by edits or listed in 'dropped'. The result is checked; you get it back.",
          {"edits": {"type": "array", "items": EDIT},
           "dropped": {"type": "array", "description": "failed hunks left out, each with why",
                       "items": {"type": "object", "properties": {
                           "file": {"type": "string"}, "hunk": {"type": "integer", "description": "hunk number"},
                           "reason": {"type": "string", "description": "e.g. 'aie2_get_sensors() doesn't exist "
                                                                       "in this kernel'"}},
                           "required": ["file", "hunk", "reason"]}},
           "note": {"type": "string", "description": "short, e.g. 'adapt to missing per-device lock; "
                                                     "use dev_lock instead; drop the sensor hunks, no sensors "
                                                     "support here'"}}, ["edits", "note"]),
    _tool("give_up", "Finish without edits when the fix can't sensibly be adapted (the code doesn't exist in "
          "this kernel, it needs prerequisites first, ...).",
          {"reason": {"type": "string"}}, ["reason"]),
]
FINAL_TOOLS = {"propose_edits", "give_up"}

SYSTEM_PROMPT = """\
You backport upstream Linux kernel fixes to an older SUSE kernel. An upstream \
patch did not apply cleanly. Adapt the hunks that failed so the fix does the \
same thing on the SUSE code.

Work like a careful kernel engineer:
- First understand what the fix does (its message and diff) and why the hunks \
fail: compare the function in "suse" with "upstream_before". Use history() to \
find upstream changes SUSE lacks, and suse_patches_for() / show_suse_patch() to \
see SUSE's own changes (the patches aren't files in the trees).
- Make the smallest change that has the same effect. Keep SUSE's code style \
and existing names. Do not backport unrelated refactoring.
- If the fix depends on code that doesn't exist in this kernel, or would need \
other commits first, call give_up and say which.
- Edits apply to files in the "suse" tree as they are now (the hunks that \
applied are already in). "old" must be copied exactly from there, whole lines \
with their indentation; read the code first with get_function or read_lines.
- Edits normally go to the files the patch touches. When the fix needs it you \
may also edit another file (e.g. add a define to a header) or create a new one \
("old" empty): SUSE patches are quilt patches and can carry any file. Keep \
such additions small; if a whole missing feature would be needed, give_up and \
name the commits.
- Look things up instead of guessing; you have a limited number of lookups, \
and repeating a lookup only gets a pointer to the earlier answer.
- Every failed hunk must end up either in your edits or in 'dropped' with a \
reason (for example: the function doesn't exist in this kernel). Mention \
dropped hunks in the note. If nothing of the fix applies here, give_up.
Finish with propose_edits (or give_up)."""


def brief(ws: Workspace, subject: str, message: str, prerequisites: list[Prerequisite], hint: str = "",
          previous: str = "") -> str:
    parts = [f"Upstream commit {ws.fix[:12]}: {subject}", "", message.strip(), "",
             f"SUSE base kernel: v{ws.base_version}."]
    parts.append("\nFailed hunks (the others applied and are already in the suse files):")
    for f in ws.files:
        for n in sorted(ws.failed.get(f.path, ())):
            if n <= len(f.hunks):
                parts.append(f"\n--- {f.path}, hunk #{n}:\n{f.hunks[n - 1].rstrip()}")
    applied = [f"{f.path} #{n}" for f in ws.files for n in range(1, len(f.hunks) + 1)
               if n not in ws.failed.get(f.path, set())]
    if applied:
        parts.append(f"\nHunks that applied: {', '.join(applied)}")
    missing = [p for p in prerequisites if p.status == "missing"]
    if missing:
        parts.append("\nUpstream commits that added lines the failed hunks expect, missing in SUSE:")
        parts += [f"  {p.sha[:12]} {p.subject}" for p in missing]
    if previous:
        parts.append(f"\nA previous attempt failed:\n{previous}")
    if hint:
        parts.append(f"\nHint from the engineer: {hint}")
    return "\n".join(parts)


# Applying the model's edits

@dataclass
class Proposal:
    edits: list[dict]
    note: str
    dropped: list[dict] = field(default_factory=list)  # [{file, hunk, reason}] failed hunks left out on purpose


# Lines too common to show whether a hunk made it into the result.
TRIVIAL_LINES = {"", "{", "}", "};", "break;", "return 0;", "return ret;", "else", "} else {", "default:",
                 "return;", "goto out;", "out:", "#endif", "#else"}


def hunk_header(hunk: str) -> str:
    """The function context of a hunk's @@ line, e.g. "static int aie2_get_sensors(...)"."""
    first = hunk.splitlines()[0] if hunk else ""
    return first.split("@@", 2)[-1].strip() if first.count("@@") >= 2 else ""


def _meaningful(lines: list[str]) -> set[str]:
    return {line.strip() for line in lines if line.strip() not in TRIVIAL_LINES}


def hunk_window(lines: list[str], hunk: str, margin: int = 3) -> tuple[int, int] | None:
    """Where a hunk sits in a file (0-based line range, with a margin), found by its expected lines."""
    expected = _meaningful(hunk_expected_lines(hunk))
    hits = [i for i, line in enumerate(lines) if line.strip() in expected]
    if not hits:
        return None
    return min(hits) - margin, max(hits) + margin


def adapted_hunks(ws: Workspace, edits: list[dict]) -> set[tuple[str, int]]:
    """Failed hunks some edit works on: an edit's text lies where the hunk belongs in the SUSE file.

    The edit typically replaces exactly the lines SUSE has differently from upstream, so it is
    matched by position (around the hunk's context lines), not by content.
    """
    out = set()
    before = ws.work / "b0" if (ws.work / "b0").exists() else ws.b
    for f in ws.files:
        numbers = ws.failed.get(f.path, set())
        path = before / f.path
        if not numbers or not path.exists():
            continue
        text = path.read_text(errors="replace")
        lines = text.splitlines()
        spans = []
        for e in edits:
            old = str(e.get("old", ""))
            if str(e.get("file", "")).strip().lstrip("/") == f.path and old and (at := text.find(old)) >= 0:
                first = text.count("\n", 0, at)
                spans.append((first, first + old.count("\n")))
        for n in numbers:
            if n > len(f.hunks):
                continue
            # A hunk inside a function the SUSE file doesn't have can't have been adapted, however
            # similar its context lines look to code nearby.
            function = CALL_RE.search(hunk_header(f.hunks[n - 1]))
            if function and not re.search(rf"\b{re.escape(function.group(1))}\s*\(", text):
                continue
            if (window := hunk_window(lines, f.hunks[n - 1])) and \
                    any(start <= window[1] and end >= window[0] for start, end in spans):
                out.add((f.path, n))
    return out


def dropped_hunks(ws: Workspace, edits: list[dict] | None = None) -> list[tuple[str, int, str]]:
    """Failed hunks whose change isn't in the result (work/b): [(file, number, function)].

    A hunk counts as there when most of its meaningful added lines occur in the file, or,
    for a hunk that only removes code, when its removed lines are gone, or when one of
    ``edits`` works on its lines (adapted rather than applied as is).
    """
    adapted = adapted_hunks(ws, edits or [])
    out = []
    for f in ws.files:
        numbers = ws.failed.get(f.path, set())
        if not numbers:
            continue
        path = ws.b / f.path
        lines = {line.strip() for line in path.read_text(errors="replace").splitlines()} if path.exists() else set()
        for n in sorted(numbers):
            if n > len(f.hunks):
                continue
            body = f.hunks[n - 1].splitlines()[1:]
            added = [l[1:].strip() for l in body if l.startswith("+") and l[1:].strip() not in TRIVIAL_LINES]
            removed = [l[1:].strip() for l in body if l.startswith("-") and l[1:].strip() not in TRIVIAL_LINES]
            if added:
                there = sum(line in lines for line in added) * 2 >= len(added)
            else:
                there = bool(removed) and not any(line in lines for line in removed)
            if not there and (f.path, n) not in adapted:
                out.append((f.path, n, hunk_header(f.hunks[n - 1])))
    return out


def normalize_dropped(value) -> list[dict]:
    if isinstance(value, str):
        try:
            value = json.loads(value, strict=False)
        except ValueError:
            return []
    if isinstance(value, dict):
        value = [value]
    return [d for d in value if isinstance(d, dict)] if isinstance(value, list) else []


def unexplained_drops(ws: Workspace, dropped: list[dict],
                      edits: list[dict] | None = None) -> tuple[list[tuple[str, int, str, str]], list[str]]:
    """([(file, hunk, function, reason)] for dropped hunks, problems for drops without a reason)."""
    reasons = {}
    for d in dropped:
        try:
            reasons[(str(d.get("file", "")).strip().lstrip("/"), int(d.get("hunk")))] = str(d.get("reason", "")).strip()
        except (TypeError, ValueError):
            continue
    explained, missing = [], []
    for file, n, function in dropped_hunks(ws, edits):
        reason = reasons.get((file, n), "")
        where = f"{file} hunk #{n}" + (f" (@@ {function})" if function else "")
        if reason:
            explained.append((file, n, function, reason))
        else:
            missing.append(where)
    if not missing:
        return explained, []
    return explained, [
        "These failed hunks aren't in your result: " + "; ".join(missing) + ".",
        "For each one, either add edits that make its change, or list it in 'dropped' as "
        "{file, hunk, reason} when it can't apply to this kernel (e.g. the function doesn't exist here).",
    ]


def normalize_edits(edits) -> tuple[list[dict], str]:
    """Models sometimes send the array as a JSON string; return (edits, problem)."""
    if isinstance(edits, str):
        try:
            # strict=False: models copy kernel indentation as raw tabs into the strings.
            edits = json.loads(edits, strict=False)
        except ValueError as exc:
            return [], f"'edits' must be an array of {{file, old, new, why}} objects; the text sent isn't valid JSON ({exc})"
    if isinstance(edits, dict):
        edits = [edits]
    if not isinstance(edits, list) or not all(isinstance(e, dict) for e in edits):
        return [], "'edits' must be an array of {file, old, new, why} objects"
    if not edits:
        return [], "'edits' is empty"
    return edits, ""


def apply_edits(ws: Workspace, edits) -> list[str]:
    """Apply edits to work/b; return problems (nothing is changed if there are any)."""
    edits, problem = normalize_edits(edits)
    if problem:
        return [problem]
    problems, new_text = [], {}
    in_patch = {f.path for f in ws.files}
    created: set[str] = set()
    for i, e in enumerate(edits, 1):
        file, old, new = str(e.get("file", "")).strip().lstrip("/"), str(e.get("old", "")), str(e.get("new", ""))
        if not file or ".." in Path(file).parts or file.startswith((".pc/", ".git/")):
            problems.append(f"edit {i}: bad path {file!r}")
            continue
        if old == new:
            problems.append(f"edit {i} changes nothing (old and new are the same). If the fix is already in "
                            "the SUSE code, call give_up and say where.")
            continue
        text = new_text.get(file)
        if text is None:
            # Patch files are in b (with the hunks that applied); others come from the tree.
            # SUSE patches are quilt patches, so the patch may carry extra or new files.
            path = ws.b / file if file in in_patch else ws.base / file
            exists = path.exists()
            text = path.read_text(errors="replace") if exists else ""
            if not exists:
                if old.strip():
                    problems.append(f"edit {i}: {file} doesn't exist; to create it, leave 'old' empty")
                    continue
                created.add(file)
        if not old.strip():
            if file in created and not text:
                new_text[file] = new
                continue
            problems.append(f"edit {i}: 'old' is empty (that only works to create a new file)")
            continue
        count = text.count(old)
        if count != 1:
            near = ""
            first = next((line for line in old.splitlines() if line.strip()), "")
            if count == 0 and first.strip() and first.strip() in text:
                near = " (its first line exists, so check the indentation and the following lines)"
            problems.append(f"edit {i} in {file}: 'old' occurs {count} times, it must occur exactly once{near}")
            continue
        new_text[file] = text.replace(old, new, 1)
    if not problems:
        for file, text in new_text.items():
            if file not in in_patch:
                # Add the file to the patch, like `quilt add`: its old version goes to a/.
                original = ws.base / file
                for side in (ws.a, ws.b):
                    (side / file).parent.mkdir(parents=True, exist_ok=True)
                if original.exists():
                    shutil.copyfile(original, ws.a / file)
                ws.files.append(FilePatch(file, "", [], new=not original.exists()))
                in_patch.add(file)
            (ws.b / file).write_text(text)
    return problems


async def build_patch(ws: Workspace, original: str, note: str, user: str) -> str:
    """The original header with the note, and fresh diffs of a -> b for every file."""
    header, _ = split_patch(original)
    head, sep, stat = header.partition("\n---\n")
    if note:
        note_line = f"[{user}: {note.strip().rstrip('.')}]" if user else f"[{note.strip()}]"
        lines = head.split("\n")
        at = next((i for i, line in enumerate(lines) if line.startswith("Acked-by:")), len(lines))
        lines[at:at] = [note_line]
        head = "\n".join(lines)
    diffs = []
    for f in ws.files:
        a, b = ws.a / f.path, ws.b / f.path
        old_label = "/dev/null" if not a.exists() else f"a/{f.path}"
        code, out = await run(ws.work, "diff", "-u", "-p", "--label", old_label, "--label", f"b/{f.path}",
                              str(a) if a.exists() else "/dev/null", str(b))
        if code == 1:
            mode = "new file mode 100644\n" if not a.exists() else ""
            diffs.append(f"diff --git a/{f.path} b/{f.path}\n{mode}{out}")
    return f"{head}\n---\n" + "".join(diffs)


# The session

class Session:
    """One model conversation for a patch: tools until propose_edits/give_up."""

    def __init__(self, cfg: OllamaConfig, tools: CodeTools, log, transport: httpx.AsyncBaseTransport | None = None,
                 transcript: Path | None = None):
        self.transcript = transcript  # the conversation so far, rewritten after every reply
        self.cfg = cfg
        self.tools = tools
        self.log = log
        self.transport = transport
        self.messages: list[dict] = []
        self.lookups = 0
        self.num_ctx = 0
        self.can_think = True
        self.overfull = False  # the conversation reached the context window
        self.numbered = 0  # lookups so far, for "[lookup #n]"
        self.seen: dict[str, tuple[int, int]] = {}  # lookup key -> (number, message index)
        self.reads: dict[tuple[str, str], list[tuple[int, int, int, int]]] = {}  # (tree, file) -> ranges
        self.servers = ollama.Failover(cfg, cfg.assistant_model, transport, log)

    @staticmethod
    def _key(name: str, args: dict) -> str:
        return f"{name} {json.dumps(args, sort_keys=True)}"

    def _available(self, index: int) -> bool:
        """The earlier result is still in the conversation (not trimmed away)."""
        return index < len(self.messages) and not self.messages[index]["content"].startswith("[trimmed")

    def earlier(self, name: str, args: dict) -> str:
        """A pointer to an earlier identical lookup (or a read_lines range already shown), else ""."""
        if (hit := self.seen.get(self._key(name, args))) and self._available(hit[1]):
            return f"Same as lookup #{hit[0]} above; nothing has changed since."
        if name == "read_lines":
            try:
                start, end = int(args["start"]), int(args["end"])
            except (KeyError, TypeError, ValueError):
                return ""
            end = min(end, start + READ_LIMIT - 1)
            for s0, e0, number, index in self.reads.get((args.get("tree", ""), args.get("file", "")), []):
                if s0 <= start and end <= e0 and self._available(index):
                    return f"Lines {start}-{end} were already shown in lookup #{number} (lines {s0}-{e0})."
        return ""

    def remember(self, name: str, args: dict, index: int) -> None:
        self.seen[self._key(name, args)] = (self.numbered, index)
        if name == "read_lines":
            try:
                start, end = int(args["start"]), int(args["end"])
            except (KeyError, TypeError, ValueError):
                return
            key = (args.get("tree", ""), args.get("file", ""))
            self.reads.setdefault(key, []).append((start, min(end, start + READ_LIMIT - 1), self.numbered, index))

    async def inspect_model(self, client: httpx.AsyncClient) -> None:
        """Context size (0 in the config = the model's maximum) and whether it can think and call tools."""
        try:
            resp = await self.servers.post(client, "/api/show", {"model": self.cfg.assistant_model})
        except httpx.TransportError as exc:
            raise RuntimeError(f"Ollama: cannot reach {self.servers.url}: {exc}") from exc
        if resp.status_code == 404:
            raise RuntimeError(f"Ollama has no model {self.cfg.assistant_model}; pull it first")
        data = resp.json() if resp.is_success else {}
        caps = data.get("capabilities")
        if caps is not None and "tools" not in caps:
            raise RuntimeError(f"{self.cfg.assistant_model} doesn't support tool calls; pick another model")
        # Older servers don't report capabilities; assume the best and let the server complain.
        self.can_think = caps is None or "thinking" in caps
        info = data.get("model_info", {})
        self.num_ctx = self.cfg.num_ctx or next(
            (int(v) for k, v in info.items() if k.endswith(".context_length")), 32768)

    def trim(self) -> None:
        """Shorten the oldest tool results when the conversation nears the context size.

        Rare on purpose: changing earlier messages defeats Ollama's prompt cache, so
        the whole conversation gets evaluated again.
        """
        # C code is ~3 characters per token; after an overflow, make real room.
        limit = int(self.num_ctx * (0.5 if self.overfull else 0.8) * 3)
        size = sum(len(m.get("content") or "") for m in self.messages)
        for m in self.messages:
            if size <= limit:
                break
            if m["role"] == "tool" and not m["content"].startswith("[trimmed"):
                size -= len(m["content"])
                m["content"] = "[trimmed to save context; look it up again if needed]"

    async def chat(self, client: httpx.AsyncClient, tools: list[dict]) -> dict:
        think = self.cfg.backport_think.strip().lower()
        off = not self.can_think or think in ("", "off", "false", "no")
        body = {
            "model": self.cfg.assistant_model, "messages": self.messages, "tools": tools, "stream": False,
            "think": False if off else think,
            "options": {"num_ctx": self.num_ctx, "temperature": self.cfg.temperature},
        }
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
        data = resp.json()
        self.check_overflow(int(data.get("prompt_eval_count") or 0))
        return data["message"]

    def check_overflow(self, prompt_tokens: int) -> None:
        """Ollama silently drops the start of a conversation that outgrows num_ctx (instructions
        included). Notice when it gets close, say so once, and trim harder from then on."""
        estimated = sum(len(m.get("content") or "") for m in self.messages) // 3
        used = max(prompt_tokens, estimated)
        if used >= 0.95 * self.num_ctx and not self.overfull:
            self.overfull = True
            self.log(f"    (the conversation filled the context window: ~{used} of {self.num_ctx} tokens; "
                     "older lookups are dropped from now on. A larger num_ctx would help.)", "yellow")

    def save(self) -> None:
        if self.transcript:
            self.transcript.write_text(json.dumps(self.messages, indent=1))

    @staticmethod
    def arguments(call: dict) -> dict:
        args = call["function"].get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args, strict=False)
            except ValueError:
                args = {}
        return args if isinstance(args, dict) else {}

    async def lookup(self, name: str, args: dict) -> str:
        """Run a read-only tool, or point to an identical earlier lookup (free)."""
        shown = ", ".join(f"{k}={v}" for k, v in args.items())
        if pointer := self.earlier(name, args):
            self.log(f"    ↳ {name}({shown[:90]}) → repeat, pointed to the earlier result", "dim")
            return pointer
        self.lookups += 1
        self.numbered += 1
        result = f"[lookup #{self.numbered}]\n" + await self.tools.call(name, args)
        self.remember(name, args, len(self.messages))
        self.log(f"    ↳ {name}({shown[:90]}) → {len(result)} chars", "dim")
        return result

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.servers.url, timeout=self.cfg.backport_timeout,
                                 transport=self.transport)

    async def run(self, first_message: str, check) -> Proposal | str:
        """Talk until the model proposes edits that pass ``check`` (async, returns problems),
        gives up (returns its reason as str), or runs out of attempts."""
        self.messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": first_message}]
        attempts, nudges = 0, 0
        await self.servers.start()
        async with self.client() as client:
            await self.inspect_model(client)
            self.log(f"    {self.cfg.assistant_model}, context {self.num_ctx} tokens, "
                     f"{'thinking ' + self.cfg.backport_think if self.can_think else 'no thinking'}, "
                     f"{self.cfg.tool_budget} lookups per attempt", "dim")
            while True:
                exhausted = self.lookups >= self.cfg.tool_budget
                tools = [t for t in TOOLS if not exhausted or t["function"]["name"] in FINAL_TOOLS]
                self.trim()
                msg = await self.chat(client, tools)
                calls = msg.get("tool_calls") or []
                self.messages.append({"role": "assistant", "content": msg.get("content", ""),
                                      **({"tool_calls": calls} if calls else {})})
                self.save()
                if not calls:
                    nudges += 1
                    if nudges > 2:
                        return "the model stopped without proposing edits"
                    self.messages.append({"role": "user", "content": "Continue: use the tools, then finish with "
                                                                     "propose_edits or give_up."})
                    continue
                for call in calls:
                    name, args = call["function"]["name"], self.arguments(call)
                    if name == "give_up":
                        # Close the call, so the conversation can go on with questions.
                        self.messages.append({"role": "tool", "content": "Noted.", "tool_name": name})
                        self.save()
                        return str(args.get("reason", "no reason given"))
                    if name == "propose_edits":
                        attempts += 1
                        edits, _ = normalize_edits(args.get("edits"))
                        proposal = Proposal(edits or args.get("edits") or [], str(args.get("note", "")),
                                            normalize_dropped(args.get("dropped")))
                        self.log(f"    attempt {attempts}: {len(proposal.edits)} edit(s), "
                                 f"{len(proposal.dropped)} hunk(s) dropped", "dim")
                        problems = await check(proposal)
                        if not problems:
                            self.messages.append({"role": "tool", "tool_name": name, "content":
                                                  "Accepted: the adapted patch applies"
                                                  + (" and compiles" if self.cfg.compile_check else "")
                                                  + ". The engineer is reviewing it now."})
                            self.save()
                            return proposal
                        result = "Rejected:\n" + "\n".join(problems)
                        self.log("      " + result.replace("\n", "\n      ")[:600], "yellow")
                        if attempts >= self.cfg.attempts:
                            self.messages.append({"role": "tool", "content": result, "tool_name": name})
                            self.save()
                            return f"no working edits after {attempts} attempts; last problems:\n" + "\n".join(problems)
                        self.lookups = 0  # a fresh budget for the next attempt
                        result += "\nFix this and call propose_edits again (or give_up)."
                    elif exhausted:
                        result = "No lookups left: call propose_edits or give_up now."
                    else:
                        result = await self.lookup(name, args)
                    self.messages.append({"role": "tool", "content": result, "tool_name": name})

    async def ask(self, question: str, budget: int = 10) -> str:
        """Answer the engineer's question about this backport, in the same conversation.

        The model may look things up (read-only tools, up to ``budget``) but not edit.
        """
        self.messages.append({"role": "user", "content":
                              f"Question from the engineer about this backport:\n{question}\n\n"
                              "Answer it directly and concisely. Look things up with the tools if you need "
                              "to; don't propose edits now."})
        lookup_tools = [t for t in TOOLS if t["function"]["name"] not in FINAL_TOOLS]
        used = 0
        await self.servers.start()
        async with self.client() as client:
            if not self.num_ctx:
                await self.inspect_model(client)
            while True:
                self.trim()
                msg = await self.chat(client, lookup_tools if used < budget else [])
                calls = msg.get("tool_calls") or []
                self.messages.append({"role": "assistant", "content": msg.get("content", ""),
                                      **({"tool_calls": calls} if calls else {})})
                self.save()
                if not calls:
                    return (msg.get("content") or "").strip() or "(no answer)"
                for call in calls:
                    name, args = call["function"]["name"], self.arguments(call)
                    if name in FINAL_TOOLS:
                        result = "Not now: just answer the question."
                    elif used >= budget:
                        result = "No more lookups for this question; answer with what you know."
                    else:
                        used += 1
                        result = await self.lookup(name, args)
                    self.messages.append({"role": "tool", "content": result, "tool_name": name})

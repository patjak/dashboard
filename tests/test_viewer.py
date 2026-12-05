import asyncio
import json
import subprocess

import httpx

from dashboard.config import OllamaConfig
from dashboard.review import Review, Subject, UpstreamTools
from dashboard.viewer import PatchView, ViewerScreen, style_line

PATCH = """commit 1111111111111111111111111111111111111111
Author:     A <a@x>

    drm: fix a leak

    Fixes: 2222222222 ("drm: add a leak")
    Signed-off-by: A <a@x>
---
 a.c | 2 +-
 b.c | 1 +

diff --git a/a.c b/a.c
index 1..2 100644
--- a/a.c
+++ b/a.c
@@ -1,3 +1,3 @@ int f(void)
 int x;
-int leak;
+int fixed;
@@ -10,2 +10,2 @@ int g(void)
-old
+new
diff --git a/b.c b/b.c
--- a/b.c
+++ b/b.c
@@ -1 +1,2 @@
 keep
+added leak check
"""


def test_lines_are_drawn_in_colour():
    from textual.app import App

    class A(App):
        def compose(self):
            yield PatchView("+added\n-removed\n context\n")

    async def run():
        app = A()
        async with app.run_test(size=(40, 6)):
            view = app.query_one(PatchView)
            colours = [view.render_line(y)._segments[0].style.color for y in range(3)]
            assert colours[0] != colours[2] and colours[1] != colours[2] and colours[0] != colours[1]

    asyncio.run(run())


def test_colours():
    assert style_line("+int fixed;").style == "green" and style_line("-int leak;").style == "red"
    assert style_line("diff --git a/a.c b/a.c").style == "bold yellow"
    hunk = style_line("@@ -1,3 +1,3 @@ int f(void)")
    assert hunk.style == "cyan" and any(span.style == "magenta" for span in hunk.spans)
    assert style_line("commit 1111111").style == "bold yellow"
    assert style_line("    Signed-off-by: A <a@x>").style == "dim cyan"
    assert style_line(" context").style == ""


class Host:
    """An app showing one ViewerScreen."""

    @staticmethod
    def make(screen):
        from textual.app import App

        class ViewerApp(App):
            def on_mount(self):
                self.push_screen(screen)

        return ViewerApp()


def test_moving_around_and_search():
    screen = ViewerScreen("drm: fix a leak", Subject("kernel", "t", PATCH), OllamaConfig())

    async def run():
        app = Host.make(screen)
        async with app.run_test(size=(100, 12)) as pilot:
            await pilot.pause()
            view = screen.query_one(PatchView)
            lines = PATCH.splitlines()
            assert view.has_focus and view.cursor == 0
            await pilot.press("j", "j")
            assert view.cursor == 2
            await pilot.press("right_parenthesis")
            await pilot.pause()
            assert lines[view.cursor] == "diff --git a/a.c b/a.c"
            await pilot.press("right_curly_bracket", "at")
            await pilot.pause()
            assert lines[view.cursor].startswith("@@ -10,2")
            await pilot.press("right_parenthesis")
            await pilot.pause()
            assert lines[view.cursor] == "diff --git a/b.c b/b.c"
            top = round(view.scroll_offset.y)
            assert top <= view.cursor < top + view.scrollable_content_region.height  # on screen
            await pilot.press("left_parenthesis")
            await pilot.pause()
            assert lines[view.cursor] == "diff --git a/a.c b/a.c"
            await pilot.press("G")
            assert view.cursor == len(lines) - 1
            await pilot.press("g", "slash", *"leak", "enter")
            await pilot.pause()
            hits = [n for n, line in enumerate(lines) if "leak" in line.lower()]
            assert view.cursor == hits[0] and view.has_focus
            await pilot.press("n", "n")
            await pilot.pause()
            assert view.cursor == hits[2]
            await pilot.press("N")
            await pilot.pause()
            assert view.cursor == hits[1]
            # No way to make the text again: [ and ] only say so.
            await pilot.press("right_square_bracket")
            await pilot.pause()
            assert screen.context == 3
            # Esc in the search field cancels the search, not the viewer.
            await pilot.press("slash", "x", "escape")
            await pilot.pause()
            assert app.screen is screen and view.has_focus
            assert screen.check_action("review", ()) is False  # no model: no AI review
            await pilot.press("q")
            await pilot.pause()
            assert app.screen is not screen

    asyncio.run(run())


def git(cwd, *args):
    env = {"GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@x", "GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": "a@x",
           "HOME": str(cwd), "PATH": "/usr/bin:/bin"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def test_upstream_tools(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "drivers").mkdir()
    (tmp_path / "drivers/a.c").write_text("int x;\nint leak;\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-q", "-m", "drm: add a leak")
    (tmp_path / "drivers/a.c").write_text("int x;\nint fixed;\n")
    git(tmp_path, "commit", "-q", "-am", "drm: fix a leak")
    sha = git(tmp_path, "rev-parse", "HEAD")
    tools = UpstreamTools(tmp_path, sha)

    def run(name, **args):
        return asyncio.run(tools.run(name, args))

    assert run("read_file", path="drivers/a.c") == "1: int x;\n2: int fixed;"
    assert run("read_file", path="drivers/a.c", at="before", start=2) == "2: int leak;"
    assert run("read_file", path="../etc/passwd").startswith("error: bad path")
    assert run("read_file", path="nope.c") == "nope.c doesn't exist there"
    assert run("grep", pattern="leak|fixed") == "drivers/a.c:2:int fixed;"
    assert run("grep", pattern="leak", at="before", path="drivers") == "drivers/a.c:2:int leak;"
    assert "drm: add a leak" in run("show_commit", commit=git(tmp_path, "rev-parse", "HEAD^"))
    assert run("show_commit", commit="HEAD; rm -rf") == "give a commit id (hex)"
    assert run("file_history", path="drivers/a.c").splitlines()[1].endswith("drm: add a leak")


class FakeOllama:
    """/api/show and /api/chat: first a lookup, then the review; later answers to questions."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.chats = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/api/show":
            return httpx.Response(200, json={"capabilities": ["completion", "tools"],
                                             "model_info": {"x.context_length": 32768}})
        self.chats.append(body)
        return httpx.Response(200, json={"message": self.replies.pop(0)})


def test_review_with_a_lookup_and_a_question(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "a.c").write_text("int fixed;\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-q", "-m", "fix")
    sha = git(tmp_path, "rev-parse", "HEAD")
    fake = FakeOllama([
        {"content": "", "tool_calls": [{"function": {"name": "read_file", "arguments": {"path": "a.c"}}}]},
        {"content": "## What it fixes\nA leak."},
        {"content": "No prerequisites."},
    ])
    logged = []
    subject = Subject("kernel", "drm: fix a leak", PATCH, ["SL-16.1: needed"], sha=sha, linux=tmp_path)
    review = Review(OllamaConfig(model="m", backport_think="off"), subject, logged.append,
                    transport=httpx.MockTransport(fake))
    assert asyncio.run(review.start()) == "## What it fixes\nA leak."
    first = fake.chats[0]
    assert "upstream Linux kernel commit" in first["messages"][0]["content"] and first["tools"]
    assert "- SL-16.1: needed" in first["messages"][1]["content"] and "diff --git a/a.c" in first["messages"][1]["content"]
    assert fake.chats[1]["messages"][-1] == {"role": "tool", "content": "1: int fixed;", "tool_name": "read_file"}
    assert logged == ["looking up: read_file(path=a.c)"]
    assert asyncio.run(review.ask("Prerequisites?")) == "No prerequisites."
    assert fake.chats[2]["messages"][-1] == {"role": "user", "content": "Prerequisites?"}
    # A pull request: no code tools.
    pr = Review(OllamaConfig(model="m"), Subject("pr", "PR 1", "Pull request me/x#1: t\n"))
    assert pr.tools is None and "pull request for its maintainer" in pr.messages[0]["content"]


def test_the_review_pane(monkeypatch):
    fake = FakeOllama([{"content": "**Looks right.**"}, {"content": "Yes."}])
    transport = httpx.MockTransport(fake)
    original = Review.client
    monkeypatch.setattr(Review, "client", lambda self: (setattr(self, "transport", transport), original(self))[1])
    screen = ViewerScreen("PR 1", Subject("pr", "PR 1", "Pull request me/x#1: t\n+x\n"), OllamaConfig(model="m"),
                          url="https://github.com/me/x/pull/1")

    async def run():
        app = Host.make(screen)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            assert screen.check_action("review", ()) and screen.check_action("open", ())
            await pilot.press("a")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "Looks right." in screen.conversation and screen.query_one("#ask").has_focus
            await pilot.press(*"Merge it?", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "**You:** Merge it?" in screen.conversation and screen.conversation.rstrip().endswith("Yes.")
            await pilot.press("escape")  # back to the text, still open
            await pilot.pause()
            assert app.screen is screen and screen.query_one(PatchView).has_focus
            await pilot.press("tab")
            await pilot.pause()
            assert screen.query_one("#ask").has_focus

    asyncio.run(run())


def test_more_and_less_context():
    made = []

    async def remake(context):
        made.append(context)
        # More context: more lines before each file's hunks.
        return PATCH.replace("@@ -1,3", "\n".join(["@@ -1,3"] + [" ctx"] * context), 1)

    screen = ViewerScreen("t", Subject("kernel", "t", PATCH), OllamaConfig(), remake=remake)

    async def run():
        app = Host.make(screen)
        async with app.run_test(size=(100, 20)) as pilot:
            await pilot.pause()
            view = screen.query_one(PatchView)
            await pilot.press("right_parenthesis", "right_parenthesis")  # in b.c
            await pilot.pause()
            await pilot.press("right_square_bracket")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert made == [4] and screen.context == 4 and " ctx" in view.raw
            assert "4 lines of context" in str(screen.query_one("#heading").render())
            assert not app._notifications  # no popup
            assert view.raw[view.cursor] == "diff --git a/b.c b/b.c"  # still at the same file
            assert screen.subject.text.count(" ctx") == 4  # what a review would get
            for _ in range(6):
                await pilot.press("left_square_bracket")
                await app.workers.wait_for_complete()
            assert made[-1] == 0 and screen.context == 0  # not below 0

    asyncio.run(run())


def test_arrows_scroll_and_shift_goes_faster():
    text = "\n".join(f"line {n}" for n in range(100))
    screen = ViewerScreen("t", Subject("kernel", "t", text), OllamaConfig())

    async def run():
        app = Host.make(screen)
        async with app.run_test(size=(60, 20)) as pilot:
            await pilot.pause()
            view = screen.query_one(PatchView)
            await pilot.press("j", "j")  # the cursor on screen line 2
            await pilot.press("down")
            await pilot.pause()
            assert round(view.scroll_offset.y) == 1 and view.cursor == 3  # scrolled; the cursor kept its place
            await pilot.press("shift+down")
            await pilot.pause()
            assert round(view.scroll_offset.y) == 11 and view.cursor == 13
            await pilot.press("shift+up", "up")
            await pilot.pause()
            assert round(view.scroll_offset.y) == 0 and view.cursor == 2
            await pilot.press("up", "up")  # at the top: the cursor moves instead
            await pilot.pause()
            assert view.cursor == 0
            await pilot.press("G")
            await pilot.pause()
            bottom = round(view.scroll_offset.y)
            await pilot.press("down")  # at the bottom: nothing further
            await pilot.pause()
            assert round(view.scroll_offset.y) == bottom and view.cursor == 99

    asyncio.run(run())


def test_the_backport_helper_uses_the_viewer(tmp_path):
    from textual.app import App
    from textual.screen import Screen

    from dashboard.screens import ScreenUi

    made = []

    async def remake(context):
        made.append(context)
        return PATCH

    class A(App):
        async def on_mount(self):
            self.push_screen(Screen())

    async def run():
        app = A()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            ui = ScreenUi(app.screen, viewer="tig", ollama=OllamaConfig(model="m"))
            shown = app.run_worker(ui.view("1111111111", PATCH, remake=remake, sha="1" * 40, linux=tmp_path))
            await pilot.pause()
            viewer = app.screen
            assert isinstance(viewer, ViewerScreen) and viewer.subject.sha == "1" * 40
            assert viewer.subject.linux == tmp_path and viewer.check_action("review", ())
            await pilot.press("right_square_bracket")
            await pilot.pause(0.3)
            assert made == [4]
            await pilot.press("q")
            await pilot.pause()
            await shown.wait()  # the backport goes on once the viewer is closed
            assert shown.is_finished

    asyncio.run(run())

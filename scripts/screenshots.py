"""Make the README's screenshots (docs/screenshots/*.svg) from made-up demo data.

    python3 scripts/screenshots.py

Runs the real app in a temporary directory with a demo config and database: nothing is fetched,
no service is contacted, and your own config, database and repositories aren't touched.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dashboard import app as dashboard_app  # noqa: E402
from dashboard import report, screens  # noqa: E402
from dashboard.config import load_config  # noqa: E402
from dashboard.models import Item  # noqa: E402
from dashboard.review import Subject  # noqa: E402
from dashboard.sources import gitfixes  # noqa: E402
from dashboard.store import Store  # noqa: E402
from dashboard.viewer import ViewerScreen  # noqa: E402

OUT = ROOT / "docs" / "screenshots"
SIZE = (150, 40)
NOW = datetime.now(timezone.utc)


def ago(**delta) -> str:
    return (NOW - timedelta(**delta)).isoformat(timespec="seconds")


BUGS = [
    Item("bugzilla", "1290001", "VUL-0: CVE-2026-41234: kernel: drm/i915: use-after-free in context teardown",
         "IN_PROGRESS", "P2", updated=ago(hours=3), kind="bug", attention=True,
         detail="needinfo? from you: is SL-16.1 affected as well?"),
    Item("bugzilla", "1290017", "gpu hangs on resume with Arc A770 after kernel update", "CONFIRMED", "P1",
         updated=ago(hours=20), kind="bug"),
    Item("bugzilla", "1289950", "amdgpu: flicker on external display at 144 Hz", "IN_PROGRESS", "P3",
         updated=ago(days=2), kind="bug"),
    Item("bugzilla", "1289712", "VUL-0: CVE-2026-40990: kernel: accel/ivpu: missing bounds check", "NEW", "P2",
         updated=ago(days=4), kind="bug"),
]
JIRA = [
    Item("jira", "PED-12001", "Intel Xe2 graphics enablement for SL-16.1", "In Progress", "Major",
         updated=ago(days=1), kind="issue"),
    Item("jira", "PED-11876", "Update the NPU driver to 6.19", "Open", "Normal", updated=ago(days=6), kind="issue"),
]
OBS = [
    Item("obs", "graphics/mesa", "mesa: build failed on openSUSE_Factory x86_64", "failed", updated=ago(hours=5),
         kind="package", attention=True),
    Item("obs", "SR#1234567", "submit home:demo:branches:graphics/intel-gpu-tools → graphics", "review",
         updated=ago(days=1), kind="request"),
    Item("obs", "home:demo/libva-utils", "libva-utils", "succeeded", updated=ago(days=3), kind="package"),
]
GITHUB = [
    Item("github", "demo/gpu-tools#42", "Add support for Battlemage power readings", "open", "PR",
         updated=ago(hours=6), kind="pr", attention=True, detail="needs review (you maintain demo/gpu-tools)"),
    Item("github", "demo/gpu-tools#40", "Crash when no GPU is present", "open", "Issue", updated=ago(days=2),
         kind="issue"),
]
GIT = [
    Item("git", "~/src/gpu-tools", "gpu-tools", "2 changed, 1 unpushed", "main", updated=ago(hours=1), kind="repo"),
    Item("git", "~/src/dashboard", "dashboard", "clean", "main", updated=ago(days=1), kind="repo"),
]
FAKE = {"bugzilla": BUGS, "jira": JIRA, "obs": OBS, "github": GITHUB, "git": GIT}

PATCH = """\
commit 5f0e3a1c9d2b7e4f8a6c1d3b5e7f9a2c4d6e8f01
Author: A Developer <dev@example.com>
Date:   Mon Nov 30 10:12:44 2026 +0100

    drm/i915: Fix use-after-free in context teardown

    The context can be freed while a request still references it.
    Take a reference for the lifetime of the request.

    Fixes: 0123456789ab ("drm/i915: Move context cleanup to a worker")
    Cc: stable@vger.kernel.org
    Signed-off-by: A Developer <dev@example.com>

diff --git a/drivers/gpu/drm/i915/gt/intel_context.c b/drivers/gpu/drm/i915/gt/intel_context.c
index 1111111..2222222 100644
--- a/drivers/gpu/drm/i915/gt/intel_context.c
+++ b/drivers/gpu/drm/i915/gt/intel_context.c
@@ -412,9 +412,11 @@ static void intel_context_retire(struct i915_active *active)
 {
 \tstruct intel_context *ce = container_of(active, typeof(*ce), active);

-\tintel_context_put(ce);
 \tif (ce->state)
 \t\t__context_unpin_state(ce->state);
+
+\t/* The request held the last reference: drop it only now. */
+\tintel_context_put(ce);
 }

 static int __intel_context_active(struct i915_active *active)
@@ -520,6 +522,7 @@ int intel_context_prepare_remote_request(struct intel_context *ce,
 \tif (rq->context != ce) {
+\t\tintel_context_get(ce);
 \t\terr = i915_active_add_request(&ce->active, rq);
 \t\tif (err)
 \t\t\treturn err;
"""

REPORT = """\
work report - demo - week 49

[YELLOW]

- [Bug 1290017] gpu hangs on resume with Arc A770 after kernel update
  Reproduced the hang and bisected it to the GuC firmware update; asked the
  reporter to test a kernel with the previous firmware.

[GREEN]

- [Bug 1290001] VUL-0: CVE-2026-41234: kernel: drm/i915: use-after-free in
  context teardown
  Backported to SL-16.0 and SL-16.1; pushed to for-next.
- [PED-12001] Intel Xe2 graphics enablement for SL-16.1
  Backported 14 xe driver fixes and reviewed the display series.
- [SR#1234567] graphics/intel-gpu-tools
  Updated to 2.1 and submitted to graphics.
"""


def demo_config(tmp: Path):
    kernel = tmp / "kernel-source"
    subprocess.run(["git", "init", "-q", str(kernel)], check=True)  # only so the CVE tab counts as set up
    (tmp / "config.toml").write_text(f"""\
[bugzilla]
email = "demo@example.com"
api_key = "demo"
[jira]
token = "demo"
[obs]
user = "demo"
[github]
accounts = ["demo"]
[git]
repos = ["~/src/gpu-tools"]
[kernel]
repo = "{kernel}"
user = "demo"
gitfix_branches = ["SL-16.0", "SL-16.1"]
[ollama]
model = "qwen3:27b"
[report]
dir = "{tmp / 'reports'}"
""")
    return load_config(tmp / "config.toml")


def demo_store(store: Store) -> None:
    for i, (cve, bug, title, cvss, deadline, branches) in enumerate([
        ("CVE-2026-41234", "1290001", "VUL-0: CVE-2026-41234: kernel: drm/i915: use-after-free in context teardown",
         "7.8", (NOW + timedelta(days=5)).date().isoformat(),
         [("SL-16.0", "pushed"), ("SL-16.1", "local"), ("SLE15-SP7", "needed")]),
        ("CVE-2026-40990", "1289712", "VUL-0: CVE-2026-40990: kernel: accel/ivpu: missing bounds check",
         "5.5", (NOW + timedelta(days=20)).date().isoformat(), [("SL-16.0", "needed"), ("SL-16.1", "maybe")]),
        ("CVE-2026-39001", "1288001", "VUL-0: CVE-2026-39001: kernel: drm/amdgpu: NULL dereference in fence wait",
         "4.4", "", [("SL-16.0", "merged"), ("SL-16.1", "merged")]),
    ]):
        store.save_cve(cve, bug=bug, title=title, cvss=cvss, deadline=deadline, checked_at=ago(hours=2),
                       summary="ACTION NEEDED!" if any(s in ("needed", "maybe") for _, s in branches) else "")
        store.set_cve_branches(cve, [{"branch": b, "state": s, "pushed_at": ago(days=1) if s == "pushed" else "",
                                      "merged_at": ago(days=3) if s == "merged" else "",
                                      "applies": "clean" if s == "needed" else ""} for b, s in branches])
    for branch, fixes in {
        "SL-16.0": [("a1b2c3d4e5f6", "drm/xe: Fix a race in the GuC submission path", "GRAPHICS", True, "clean"),
                    ("b2c3d4e5f6a7", "drm/i915/display: Check the plane state before use", "GRAPHICS", True, "fuzz"),
                    ("c3d4e5f6a7b8", "accel/ivpu: Release the job lock on error", "COMPUTE ACCELERATION", False,
                     "conflicts")],
        "SL-16.1": [("a1b2c3d4e5f6", "drm/xe: Fix a race in the GuC submission path", "GRAPHICS", True, "clean"),
                    ("d4e5f6a7b8c9", "drm/amdgpu: Correct the VCN power gating sequence", "GRAPHICS", False, "breaks"),
                    ("e5f6a7b8c9d0", "accel/amdxdna: Fix the mailbox timeout", "COMPUTE ACCELERATION", True, "clean")],
    }.items():
        items = [Item("gitfixes", sha, subject, updated=ago(days=n + 1), kind="gitfix", detail=subject,
                      extra={"sha": sha, "patches": [f"patches.suse/{subject.split(':')[0].replace('/', '-')}.patch"],
                             "applies": applies, "category": category, "stable": stable, "base": "0" * 40})
                 for n, (sha, subject, category, stable, applies) in enumerate(fixes)]
        store.save_cache(gitfixes.cache_name(branch), items)
    for title, status in [("Xe2 display bring-up on SL-16.1", "active"), ("Clean up the GPU test lab", "open"),
                          ("Write the NPU driver backport notes", "done")]:
        store.add_topic(title, status=status)
    store.add_journal("Bisected the resume hang to the GuC firmware update.", "YELLOW", "bugzilla:1290017",
                      "Bug 1290017", BUGS[1].title, ts=ago(days=1))
    store.add_journal("Reviewed the Xe2 display series, two comments sent.", "GREEN", "jira:PED-12001",
                      "PED-12001", JIRA[0].title, ts=ago(days=2))
    store.set_pinned("jira:PED-12001", True)


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        cfg = demo_config(Path(tmp))
        store = Store(Path(tmp) / "dashboard.db")
        demo_store(store)

        # Nothing real: the sources return the demo items, the kernel checks don't run.
        for name, items in FAKE.items():
            async def fetch(_cfg, items=items):
                return items
            dashboard_app.SOURCES[name] = (dashboard_app.SOURCES[name][0], fetch)
        D = dashboard_app.Dashboard
        for method in ("check_cves", "check_gitfixes", "update_gitfix_states", "update_cve_states", "startup_check"):
            setattr(D, method, lambda self, *a, **k: None)

        async def generate(config, store, period, use_ai=False, progress=None, kernel_info=None, facts=None):
            return REPORT, []
        report.generate = generate

        app = D(cfg, store)
        async with app.run_test(size=SIZE) as pilot:
            await pilot.pause(0.5)

            async def shot(name: str) -> None:
                await pilot.pause(0.3)
                app.save_screenshot(f"{name}.svg", str(OUT))
                svg = OUT / f"{name}.svg"  # the temporary directory as the usual place
                svg.write_text(svg.read_text().replace(f"{tmp}/reports", "~/.local/share/dashboard/reports"))
                print(f"docs/screenshots/{name}.svg")

            await shot("overview")
            await pilot.press("5")
            await shot("cves")
            await pilot.press("8")
            await shot("gitfixes")
            app.push_screen(ViewerScreen("a1b2c3d4e5f6 drm/i915: Fix use-after-free in context teardown",
                                         Subject("kernel", "drm/i915: Fix use-after-free", PATCH), cfg.ollama))
            await shot("viewer")
            await pilot.press("q")
            app.push_screen(screens.ReportScreen(cfg, store, report.parse_period("last")))
            await pilot.pause(0.5)
            screen = app.screen
            screen.action_ask()
            screen.query_one("#ask", screens.Input).value = "make the Xe2 item more specific"
            await shot("report")


if __name__ == "__main__":
    asyncio.run(main())

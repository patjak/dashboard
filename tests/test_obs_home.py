import asyncio
import json
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import httpx
from urllib.parse import unquote

from dashboard.config import ObsConfig
from dashboard.sources import obs

START = datetime(2026, 11, 2, tzinfo=timezone.utc)
END = datetime(2026, 11, 9, tzinfo=timezone.utc)

PROJECTS = {
    "home:me": "<directory count='0'/>",
    "home:me:branches:graphics": "<directory><entry name='intel-dpcpp'/></directory>",
    "home:me:rocm": "<directory><entry name='llamacpp'/><entry name='blender'/></directory>",
}


def fake_api(calls):
    async def api(path):
        path = unquote(path)
        calls.append(path)
        if path.startswith("/search/project/id"):
            return ET.fromstring("<collection>" + "".join(f"<project name='{p}'/>" for p in PROJECTS) + "</collection>")
        if path.startswith("/search/package/id"):
            return ET.fromstring("<collection><package project='devel:x' name='tool'/></collection>")
        if path.startswith("/search/request"):
            return ET.fromstring("<collection/>")
        if path.endswith("/intel-dpcpp/_meta"):
            return ET.fromstring("<package><scmsync>https://src.example.org/me/intel-dpcpp#main</scmsync></package>")
        if path.endswith("/_meta"):
            return ET.fromstring("<package/>")
        if path.endswith("/llamacpp/_history?limit=50"):
            when = int(datetime(2026, 11, 3, tzinfo=timezone.utc).timestamp())
            return ET.fromstring(f"<revisionlist><revision rev='3'><time>{when}</time><user>me</user>"
                                 "<comment>Update to b7000</comment></revision></revisionlist>")
        if path.endswith("/blender/_history?limit=50"):
            when = int(datetime(2026, 11, 4, tzinfo=timezone.utc).timestamp())
            return ET.fromstring(f"<revisionlist><revision rev='1'><time>{when}</time><user>me</user>"
                                 "</revision></revisionlist>")
        if path == "/source/home:me:rocm/blender":
            return ET.fromstring("<directory><linkinfo project='openSUSE:Factory' package='blender'/></directory>")
        if path.endswith("/_history?limit=50"):
            return ET.fromstring("<revisionlist/>")
        for project, listing in PROJECTS.items():
            if path == f"/source/{project}":
                return ET.fromstring(listing)
        raise AssertionError(path)

    return api


def test_home_packages():
    calls = []
    found = asyncio.run(obs.home_packages(ObsConfig(user="me"), fake_api(calls)))
    assert "@name='home:me' or starts-with(@name,'home:me:')" in calls[0]
    assert found == {("home:me:branches:graphics", "intel-dpcpp"), ("home:me:rocm", "llamacpp"),
                     ("home:me:rocm", "blender")}
    assert asyncio.run(obs.home_packages(ObsConfig(user="me", home=False), fake_api([]))) == set()
    everything = asyncio.run(obs.maintained_packages(ObsConfig(user="me"), fake_api([])))
    assert ("devel:x", "tool") in everything and ("home:me:rocm", "llamacpp") in everything


def test_scm_repo():
    assert obs.scm_repo("https://src.opensuse.org/me/intel-dpcpp#main") == ("https://src.opensuse.org", "me/intel-dpcpp", "main")
    assert obs.scm_repo("https://src.opensuse.org/me/pkg.git") == ("https://src.opensuse.org", "me/pkg", "")
    assert obs.scm_repo("https://src.opensuse.org/pool") is None and obs.scm_repo("git@host:me/x") is None


def commit(sha, login, date, message, parents=1):
    return {"sha": sha, "author": {"login": login} if login else None, "parents": [{"sha": "p"}] * parents,
            "commit": {"message": message, "author": {"date": date}}}


def test_work_in_home_projects_for_the_report(monkeypatch):
    seen = []

    def gitea(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, json=[
            commit("b", "me", "2026-11-05T10:00:00+01:00", "Fix the build\n\nlong text"),
            commit("a", "me", "2026-11-04T14:00:26+01:00", "intel-dpcpp: package version 7.2.0", parents=0),
            commit("c", "someone", "2026-11-05T11:00:00+01:00", "Theirs"),
            commit("d", "me", "2026-10-01T10:00:00+01:00", "Too old"),
        ])

    monkeypatch.setattr(obs, "GIT_TRANSPORT", httpx.MockTransport(gitea))
    monkeypatch.setattr(obs, "limited_api", lambda cfg: fake_api([]))
    acts = asyncio.run(obs.activity(ObsConfig(user="me"), START, END))
    got = sorted((a.key, a.ref, a.text) for a in acts)
    assert got == [
        ("obs:home:me:branches:graphics/intel-dpcpp", "Package home:me:branches:graphics/intel-dpcpp",
         "Committed: Fix the build"),
        ("obs:home:me:branches:graphics/intel-dpcpp", "Package home:me:branches:graphics/intel-dpcpp",
         "Created the package: intel-dpcpp: package version 7.2.0"),
        ("obs:home:me:rocm/blender", "Package home:me:rocm/blender", "Branched from openSUSE:Factory/blender"),
        ("obs:home:me:rocm/llamacpp", "Package home:me:rocm/llamacpp", "Committed: Update to b7000"),
    ]
    url = seen[0]
    assert url.host == "src.example.org" and url.path == "/api/v1/repos/me/intel-dpcpp/commits"
    assert url.params["sha"] == "main" and url.params["since"] == "2026-11-01T00:00:00Z"

    # Not a Gitea (404): nothing, no error.
    # Only the chosen home packages: intel-dpcpp and blender aren't looked at.
    acts = asyncio.run(obs.activity(ObsConfig(user="me", home_packages=["home:me:rocm/llamacpp"]), START, END))
    assert [a.text for a in acts] == ["Committed: Update to b7000"]

    monkeypatch.setattr(obs, "GIT_TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(404, text="no")))
    acts = asyncio.run(obs.activity(ObsConfig(user="me"), START, END))
    assert sorted(a.text for a in acts) == ["Branched from openSUSE:Factory/blender", "Committed: Update to b7000"]


def test_choosing_home_packages():
    cfg = ObsConfig(user="me", home_packages=["home:me:rocm/llamacpp"])
    assert asyncio.run(obs.home_packages(cfg, fake_api([]))) == {("home:me:rocm", "llamacpp")}
    cfg.home_packages = ["home:me:rocm/*"]
    assert asyncio.run(obs.home_packages(cfg, fake_api([]))) == {("home:me:rocm", "llamacpp"), ("home:me:rocm", "blender")}
    cfg.home_packages = []  # none chosen: all
    assert len(asyncio.run(obs.home_packages(cfg, fake_api([])))) == 3


def test_the_package_picker_in_settings(monkeypatch, tmp_path):
    from textual.app import App
    from textual.widgets import Input, SelectionList

    from dashboard import settings
    from dashboard.screens import ChecklistPicker, SettingsScreen

    monkeypatch.setattr(obs, "limited_api", lambda cfg: fake_api([]))
    path = tmp_path / "config.toml"
    path.write_text('[obs]\nuser = "me"\nhome_packages = ["home:me:rocm/llamacpp"]\n')

    class Host(App):
        def on_mount(self):
            self.push_screen(SettingsScreen(path))

    async def run():
        app = Host()
        async with app.run_test(size=(160, 50)) as pilot:
            await pilot.pause()
            app.screen.pick_home_packages()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            picker = app.screen
            assert isinstance(picker, ChecklistPicker)
            listing = picker.query_one(SelectionList)
            names = [listing.get_option_at_index(i).value for i in range(listing.option_count)]
            assert names == ["home:me:branches:graphics/intel-dpcpp", "home:me:rocm/blender", "home:me:rocm/llamacpp"]
            assert listing.selected == ["home:me:rocm/llamacpp"]
            listing.focus()
            await pilot.press("space")  # tick intel-dpcpp
            await pilot.pause()
            await pilot.press("ctrl+s")
            await pilot.pause()
            field = app.screen.query_one("#obs--home_packages", Input)
            assert field.value == "home:me:branches:graphics/intel-dpcpp, home:me:rocm/llamacpp"
            app.screen.action_save()
            await pilot.pause()
            assert settings.read_raw(path)["obs"]["home_packages"] == [
                "home:me:branches:graphics/intel-dpcpp", "home:me:rocm/llamacpp"]

    asyncio.run(run())

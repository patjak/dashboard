import asyncio
import stat
import tomllib

import pytest
from textual.widgets import Input, Switch

from dashboard import settings
from dashboard.app import Dashboard
from dashboard.config import load_config
from dashboard.store import Store


def test_save_roundtrip_keeps_unknown_and_omits_defaults(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[jira]\njql = "project = PED"\nfuture_option = 3\n\n[custom]\nx = "y"\n')
    values = settings.form_values(path)
    assert values["jira"]["jql"] == "project = PED"
    assert values["bugzilla"]["email"] == ""  # default

    values["bugzilla"]["email"] = "me@suse.com"
    values["bugzilla"]["api_key"] = 'se"cr\\et'
    values["obs"]["projects"] = ["hardware", "X11:XOrg"]
    values["kernel"]["refresh_hours"] = 2.5
    values["bugzilla"]["include_needinfo"] = False
    settings.save(path, values)

    data = tomllib.loads(path.read_text())
    assert data["bugzilla"] == {"email": "me@suse.com", "api_key": 'se"cr\\et', "include_needinfo": False}
    assert data["jira"] == {"jql": "project = PED", "future_option": 3}  # unknown key kept
    assert data["custom"] == {"x": "y"}
    assert data["obs"] == {"projects": ["hardware", "X11:XOrg"]}
    assert data["kernel"] == {"refresh_hours": 2.5}
    assert "ollama" not in data  # all defaults
    assert stat.S_IMODE(path.stat().st_mode) == 0o600  # may hold secrets

    config = load_config(path)
    assert config.bugzilla.email == "me@suse.com" and config.bugzilla.include_needinfo is False
    assert config.obs.projects == ["hardware", "X11:XOrg"]

    # Setting a value back to its default removes it from the file.
    values["jira"]["jql"] = settings.default(settings.SECTION["jira"], "jql")
    settings.save(path, values)
    assert tomllib.loads(path.read_text())["jira"] == {"future_option": 3}


def test_parse_value():
    obs, kern = settings.SECTION["obs"], settings.SECTION["kernel"]
    assert settings.parse_value(obs, "projects", " a, b ,, c") == ["a", "b", "c"]
    assert settings.parse_value(obs, "check_builds", False) is False
    assert settings.parse_value(kern, "refresh_hours", "1.5") == 1.5
    assert settings.parse_value(settings.SECTION["report"], "width", "80") == 80
    with pytest.raises(ValueError, match="must be a number"):
        settings.parse_value(kern, "refresh_hours", "soon")


def test_every_setting_exists_in_its_config_class():
    for section in settings.SECTIONS:
        for st in section.settings:
            settings.default(section, st.key)  # raises StopIteration on a typo


def test_settings_screen_saves_and_reloads(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))  # no ~/.bugzillarc or oscrc to fall back on
    path = tmp_path / "config.toml"
    app = Dashboard(load_config(path), Store(":memory:"))

    async def run():
        async with app.run_test(size=(140, 50)) as pilot:
            await app.workers.wait_for_complete()
            assert not app.config.bugzilla.enabled
            await pilot.press("S")
            await pilot.pause()
            screen = app.screen
            screen.query_one("#bugzilla--email", Input).value = "me@suse.com"
            screen.query_one("#bugzilla--api_key", Input).value = "key123"
            assert screen.query_one("#bugzilla--api_key", Input).password
            screen.query_one("#obs--check_builds", Switch).value = False
            await pilot.press("ctrl+s")
            await pilot.pause()
            assert app.screen is not screen  # closed after saving
            assert app.config.bugzilla.enabled and app.config.bugzilla.api_key == "key123"
            assert app.config.obs.check_builds is False

            # Closing with unsaved changes asks first.
            await pilot.press("S")
            await pilot.pause()
            app.screen.query_one("#report--name", Input).value = "someone"
            await pilot.press("escape")
            await pilot.pause()
            await pilot.press("n")  # don't close
            await pilot.pause()
            assert isinstance(app.screen, type(screen))
            app.screen.query_one("#report--width", Input).value = "wide"
            await pilot.press("ctrl+s")  # invalid number: stays open
            await pilot.pause()
            assert isinstance(app.screen, type(screen))

    asyncio.run(run())
    assert tomllib.loads(path.read_text())["bugzilla"]["email"] == "me@suse.com"

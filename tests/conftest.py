import pytest


@pytest.fixture(autouse=True)
def no_background_git_fixes(monkeypatch):
    """A Dashboard in a test must not fetch and scan the real kernel repositories."""
    from dashboard.app import Dashboard

    monkeypatch.setattr(Dashboard, "gitfixes_due", lambda self: False)

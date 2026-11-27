"""Remote data sources. Each exposes ``async fetch(config) -> list[Item]``."""

from __future__ import annotations


class SourceError(Exception):
    """A fetch failed in a way worth showing to the user."""

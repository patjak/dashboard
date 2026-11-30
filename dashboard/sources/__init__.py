"""Remote data sources. Each exposes ``async fetch(config) -> list[Item]``."""

from __future__ import annotations

import asyncio

import httpx

RETRY_STATUS = {429, 502, 503, 504}
MAX_WAIT = 30  # seconds; a longer Retry-After isn't worth sitting through


class SourceError(Exception):
    """A fetch failed in a way worth showing to the user."""


async def get_with_retry(client: httpx.AsyncClient, url: str, attempts: int = 3, **kwargs) -> httpx.Response:
    """GET, retrying rate limits (429), gateway errors (502-504) and network hiccups.

    Waits Retry-After (capped) or 1, 2, 4 ... seconds. The last response is returned for the
    caller to judge; a network error that persists is raised as httpx.TransportError.
    """
    for attempt in range(attempts):
        last = attempt == attempts - 1
        try:
            resp = await client.get(url, **kwargs)
        except httpx.TransportError:
            if last:
                raise
            await asyncio.sleep(2 ** attempt)
            continue
        if resp.status_code not in RETRY_STATUS or last:
            return resp
        try:
            wait = float(resp.headers.get("retry-after", 2 ** attempt))
        except ValueError:
            wait = 2 ** attempt
        await asyncio.sleep(min(wait, MAX_WAIT))
    raise AssertionError("unreachable")

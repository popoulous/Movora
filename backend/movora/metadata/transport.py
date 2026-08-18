"""Retrying HTTP for the metadata providers.

A source that is briefly unreachable is not a source without an answer, but a chain of
providers cannot tell the two apart: a timeout ends the primary's turn and hands the
question to whoever is left. Absorbing the blips here keeps that hand-off for real
outages, which is the only time it improves anything.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx

ATTEMPTS = 3
DEFAULT_BACKOFF_SECONDS = 1.0
_sleep = time.sleep  # patched in tests, where waiting proves nothing


def get_json(
    send: Callable[[], httpx.Response], *, backoff_seconds: float = DEFAULT_BACKOFF_SECONDS
) -> dict[str, Any]:
    """The JSON body of ``send()``, retrying while the failure still looks temporary.

    A 4xx is an answer — an unknown path, a rejected key — and asking again only spends
    the caller's time to hear it repeated, so only transport failures, 429 and 5xx come
    back for another attempt.
    """
    for attempt in range(1, ATTEMPTS + 1):
        try:
            response = send()
            response.raise_for_status()
            data: dict[str, Any] = response.json()
            return data
        except httpx.HTTPError as error:
            if attempt == ATTEMPTS or not _is_temporary(error):
                raise
            _sleep(backoff_seconds * attempt)
    raise AssertionError("unreachable: the loop above either returns or raises")


def _is_temporary(error: httpx.HTTPError) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return status == 429 or status >= 500
    return isinstance(error, httpx.TransportError)

"""A blip must not end a provider's turn.

The metadata chain hands the question on when its primary fails, so a one-second
timeout used to cost a series its best source — and the replacement's answer stuck.
These pin down what counts as worth retrying and what counts as an answer.
"""

from __future__ import annotations

import httpx
import pytest

from movora.metadata import transport


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transport, "_sleep", lambda seconds: None)


def _response(status: int, payload: dict[str, object] | None = None) -> httpx.Response:
    return httpx.Response(status, json=payload or {}, request=httpx.Request("GET", "http://x"))


def test_a_timeout_is_retried_until_it_answers() -> None:
    attempts: list[int] = []

    def send() -> httpx.Response:
        attempts.append(1)
        if len(attempts) < 3:
            raise httpx.ConnectTimeout("handshake timed out")
        return _response(200, {"ok": True})

    assert transport.get_json(send) == {"ok": True}
    assert len(attempts) == 3


def test_a_server_error_is_retried() -> None:
    attempts: list[int] = []

    def send() -> httpx.Response:
        attempts.append(1)
        return _response(200, {"ok": True}) if len(attempts) > 1 else _response(503)

    assert transport.get_json(send) == {"ok": True}
    assert len(attempts) == 2


def test_rate_limiting_is_retried() -> None:
    # Jikan answers 429 under load; that is a "later", not a "no".
    attempts: list[int] = []

    def send() -> httpx.Response:
        attempts.append(1)
        return _response(200, {"ok": True}) if len(attempts) > 1 else _response(429)

    assert transport.get_json(send) == {"ok": True}


def test_a_client_error_is_an_answer_and_is_not_retried() -> None:
    # A rejected key or an unknown path says the same thing however often it is asked.
    attempts: list[int] = []

    def send() -> httpx.Response:
        attempts.append(1)
        return _response(404)

    with pytest.raises(httpx.HTTPStatusError):
        transport.get_json(send)
    assert len(attempts) == 1


def test_a_lasting_outage_still_fails() -> None:
    attempts: list[int] = []

    def send() -> httpx.Response:
        attempts.append(1)
        raise httpx.ConnectError("down")

    with pytest.raises(httpx.ConnectError):
        transport.get_json(send)
    assert len(attempts) == transport.ATTEMPTS

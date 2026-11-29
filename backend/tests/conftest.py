"""Shared test fixtures.

The API now scans and fetches metadata automatically when a library is added, so
create_app()'s metadata providers must stay offline in tests. Every provider the app
builds (AniList, its Jikan and TMDB fallbacks, TMDB for films and series) is swapped for
a no-op — and the real network transport refuses outright, so a provider added later
can't quietly reach the internet: that once made each API test wait ~40 s on Jikan's
rate limit and its retries.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from movora import devmode as devmode_module
from movora import normalize as normalize_module
from movora import scanner as scanner_module
from movora.api import app as app_module
from movora.api.deps import get_current_user
from movora.artifacts import reset_guard
from movora.db.models import User, UserRole
from movora.domain import ParsedFields, SeriesMetadata


class _OfflineProvider:
    def fetch(self, parsed: ParsedFields) -> SeriesMetadata | None:
        return None

    def with_language(self, lang: str) -> _OfflineProvider:
        return self

    def localize(self, external_id: str) -> None:
        return None


def _offline(*_args: object, **_kwargs: object) -> _OfflineProvider:
    return _OfflineProvider()


@pytest.fixture(autouse=True)
def _test_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    # Offline metadata, and run the background workers inline for determinism.
    for provider in ("AniListProvider", "JikanProvider", "TmdbProvider"):
        monkeypatch.setattr(app_module, provider, _offline)
    monkeypatch.setattr(normalize_module, "_run_in_thread", False)
    # The developer .env may carry a real webOS token; keep the keepalive timer off so
    # creating an app in a test never calls out to LG.
    monkeypatch.setattr(devmode_module, "_run_in_thread", False)


@pytest.fixture
def advance_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[timedelta], None]:
    """The scanner's clock, frozen; call it to move time on (e.g. past MISSING_GRACE)."""
    now = [datetime.now(timezone.utc)]
    monkeypatch.setattr(scanner_module, "_now", lambda: now[0])

    def advance(by: timedelta) -> None:
        now[0] += by

    return advance


@pytest.fixture(autouse=True)
def _fresh_file_guard() -> Iterator[None]:
    """Each test registers its own data dir and library folders with the file guard."""
    reset_guard()
    yield
    reset_guard()


@pytest.fixture(autouse=True)
def _bypass_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most tests don't exercise the login gate, so every TestClient gets a dependency
    override that authenticates as a default admin. The auth tests clear it to drive the
    real gate (client.app.dependency_overrides.clear())."""
    original_init = TestClient.__init__

    def patched_init(self: TestClient, app: object, *args: object, **kwargs: object) -> None:
        overrides = getattr(app, "dependency_overrides", None)
        if overrides is not None:

            def _test_user() -> User:
                with app.state.session_factory() as session:  # type: ignore[attr-defined]
                    user: User | None = session.scalar(select(User).order_by(User.id))
                    if user is None:
                        user = User(username="tester", password_hash="", role=UserRole.ADMIN)
                        session.add(user)
                        session.commit()
                        session.refresh(user)
                    return user

            overrides[get_current_user] = _test_user
        original_init(self, app, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(TestClient, "__init__", patched_init)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real transport refuses: tests talk to fakes (``httpx.MockTransport`` and the
    providers' injectable transports keep working), never to the internet."""

    def refuse(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        raise RuntimeError(f"tests must not reach the network: {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)

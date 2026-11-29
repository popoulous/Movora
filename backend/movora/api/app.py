"""FastAPI application factory."""

from __future__ import annotations

import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from movora import __version__, settings_store
from movora.api.auth_routes import router as auth_router
from movora.api.capability_routes import router as capability_router
from movora.api.deps import get_current_user
from movora.api.device_routes import router as device_router
from movora.api.routes import router
from movora.artifacts import load_media_roots, overlaps_data_dir, own_data_dir
from movora.config import INSECURE_SECRET_KEY, Settings, get_settings
from movora.db.base import create_db_engine, create_session_factory, init_db
from movora.db.models import Library, LibraryFolder
from movora.devmode import start_devmode_timer
from movora.metadata import (
    AniListProvider,
    FallbackProvider,
    JikanProvider,
    MetadataRegistry,
    SearchOnlyProvider,
    TmdbProvider,
)
from movora.normalize import (
    clean_partials,
    dedupe_tasks,
    enqueue_requested_scans,
    enqueue_scan_all,
    requeue_interrupted,
    start_rescan_timer,
    start_workers,
)
from movora.storage import configure_required_mounts, parse_required_mounts


def _setup_file_logging(settings: Settings) -> None:
    """Mirror the server log (incl. ASGI exception tracebacks) to a rotating file next to
    the database, so errors survive the terminal. Skipped under pytest; idempotent."""
    if "pytest" in sys.modules:
        return
    root = logging.getLogger()
    if any(getattr(handler, "name", "") == "movora-file" for handler in root.handlers):
        return
    try:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            settings.data_dir / "movora.log",
            maxBytes=2_000_000,
            backupCount=3,
            encoding="utf-8",
        )
    except OSError:
        return
    handler.name = "movora-file"
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)
    logging.getLogger("uvicorn.error").propagate = True  # carries the 500 tracebacks


def _guard_own_files(settings: Settings, session_factory: sessionmaker[Session]) -> None:
    """Tell the file guard what is Movora's (the data dir) and what never is (every
    library folder), and warn about a folder that overlaps the data dir: Movora then
    leaves its files alone rather than risk an original (see movora.artifacts)."""
    own_data_dir(settings.data_dir)
    with session_factory() as session:
        load_media_roots(session)
        folders = [
            *session.scalars(select(Library.path)),
            *session.scalars(select(LibraryFolder.path)),
        ]
    for folder in folders:
        if overlaps_data_dir(folder):
            logging.getLogger("movora").warning(
                "library folder %s overlaps the data directory %s: Movora won't write or "
                "delete anything under it — move the library or MOVORA_DATA_DIR apart",
                folder,
                settings.data_dir,
            )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    _setup_file_logging(settings)
    if settings.secret_key == INSECURE_SECRET_KEY:
        logging.getLogger("movora").warning(
            "MOVORA_SECRET_KEY is the insecure default — set it before exposing Movora."
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # uvicorn configures its own loggers (with propagate=False) on startup — i.e. AFTER
        # this module imported and set up the file handler — so its access/error records
        # never reach root. Attach our movora.log handler to them directly (here, post-config)
        # so access lines + 500 tracebacks land in the file.
        if "pytest" not in sys.modules:
            file_handlers = [
                h for h in logging.getLogger().handlers if getattr(h, "name", "") == "movora-file"
            ]
            for name in ("uvicorn.error", "uvicorn.access"):
                logger = logging.getLogger(name)
                for handler in file_handlers:
                    if handler not in logger.handlers:
                        logger.addHandler(handler)
        # A crash/reload can leave a task RUNNING with its ffmpeg killed; put those
        # back in the queue and start the worker so it resumes on its own.
        normalized_dir = settings.data_dir / "normalized"
        clean_partials(normalized_dir)  # drop orphaned .part.mp4 from a killed transcode
        with app.state.session_factory() as session:
            dedupe_tasks(session)  # clean up any duplicate tasks first
            requeue_interrupted(session)
            # A rescan asked for (a library folder added/removed) right before the process
            # stopped would otherwise wait for a manual scan when AUTO_SCAN is off.
            enqueue_requested_scans(session)
            if settings_store.get_bool(session, settings_store.AUTO_SCAN):
                enqueue_scan_all(session)  # catch content added/removed while we were off
        start_workers(app.state.session_factory, normalized_dir, app.state.metadata_provider)
        start_rescan_timer(
            app.state.session_factory,
            normalized_dir,
            app.state.metadata_provider,
            settings.rescan_interval_minutes * 60,
        )
        start_devmode_timer(settings.webos_dev_token)
        yield

    app = FastAPI(title=settings.app_name, version=__version__, lifespan=lifespan)

    # Allow cross-origin clients that aren't served same-origin (the webOS TV app,
    # which authenticates with a bearer token — not cookies). The web UI is served
    # same-origin and never triggers CORS. allow_credentials stays False: with bearer
    # auth no cookies cross origins, and "*" + credentials is invalid anyway.
    origins = settings.cors_origin_list
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    # Alembic owns schema migrations; init_db just ensures the tables exist so a
    # fresh dev/test database works without a manual migration step.
    db_path = settings.db_path
    if str(db_path) != ":memory:":
        db_path.parent.mkdir(parents=True, exist_ok=True)  # ensure the data dir exists
    engine = create_db_engine(db_path)
    init_db(engine)
    # Which shares the library folders must sit on (MOVORA_REQUIRED_MOUNTS); without it a
    # folder only has to list. See movora.storage.
    configure_required_mounts(parse_required_mounts(settings.required_mounts))
    app.state.session_factory = create_session_factory(engine)
    _guard_own_files(settings, app.state.session_factory)
    # The library kind picks the provider: anime -> AniList (Jikan/MAL, then TMDB when
    # the anime sources are unreachable), film/series -> TMDB. The TMDB tier is
    # search-only: its ids live in a different space than AniList/MAL ids, so a chain
    # localize must never route one there.
    app.state.metadata_provider = MetadataRegistry(
        anime=FallbackProvider(
            AniListProvider(),
            FallbackProvider(
                JikanProvider(),
                SearchOnlyProvider(TmdbProvider("tv", settings.tmdb_api_key)),
            ),
        ),
        movie=TmdbProvider("movie", settings.tmdb_api_key),
        series=TmdbProvider("tv", settings.tmdb_api_key),
    )
    app.state.settings = settings

    app.include_router(auth_router)  # public: login gate + (admin-guarded) user management
    app.include_router(capability_router)  # public: synthetic codec probe clips (no auth)
    app.include_router(device_router)  # auth enforced per-handler (CurrentUserDep)
    app.include_router(router, dependencies=[Depends(get_current_user)])  # everything else: auth

    @app.exception_handler(OperationalError)
    async def database_busy(request: Request, exc: OperationalError) -> JSONResponse:
        # A last resort: writers keep their transactions short, so a request should never
        # wait out the busy timeout. If one still does, it is a temporary state — say so
        # (503 + Retry-After) instead of an opaque 500. Any other database error is a bug.
        if "database is locked" not in str(exc):
            raise exc
        return JSONResponse(
            status_code=503,
            content={"detail": "the server is busy writing; try again"},
            headers={"Retry-After": "2"},
        )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "app": settings.app_name, "version": __version__}

    # In production the backend serves the built SPA; in dev this is unset and the
    # frontend runs on Vite (which proxies the API). Registered last so /health and
    # the /api routes match first; the catch-all does SPA history fallback so deep
    # links like /library/1 return index.html instead of 404.
    if settings.frontend_dist is not None and settings.frontend_dist.is_dir():
        dist = settings.frontend_dist
        if (dist / "assets").is_dir():
            app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")
        index_file = dist / "index.html"

        @app.get("/{full_path:path}")
        def spa(full_path: str) -> FileResponse:
            if full_path.startswith("api"):
                raise HTTPException(status_code=404)
            candidate = dist / full_path
            if full_path and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(index_file)

    return app


app = create_app()

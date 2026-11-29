"""A file missing from a reachable folder is dropped only once it is surely gone.

The first scan that misses it only marks it (``missing_since`` + the mount it was missed
on). It goes — with its history, its mp4, variants, thumbnail and assets — once it has
stayed missing for ``MISSING_GRACE`` on that same mount: at least two scans apart. Seeing
it again, the folder going down or a remount resets the clock. Until then it holds its
place: its season still counts, its episode keeps its slot, and a file arriving on that
episode joins it (the progress belongs to the episode).
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from alembic import command
from movora import storage as storage_module
from movora.api.app import create_app
from movora.config import Settings
from movora.db.base import create_db_engine, create_session_factory, init_db
from movora.db.models import (
    Episode,
    Library,
    LibraryKind,
    MediaFile,
    MediaVariant,
    VariantStatus,
    WatchState,
)
from movora.scanner import MISSING_GRACE, apply_scan, plan_scan, scan_library
from movora.storage import RequiredMount
from movora.watch import current_user, record_watch

Clock = Callable[[timedelta], None]
MINUTE = timedelta(minutes=1)


# --- helpers -----------------------------------------------------------------------------


def _touch(path: Path, content: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _session() -> Session:
    engine = create_db_engine(":memory:")
    init_db(engine)
    return create_session_factory(engine)()


def _library(session: Session, root: Path) -> Library:
    library = Library(path=str(root), name="Anime", kind=LibraryKind.ANIME)
    session.add(library)
    session.commit()
    return library


def _scan(session: Session, library: Library, data_dir: Path | None = None) -> None:
    scan_library(session, library, title_prober=lambda _p: None, data_dir=data_dir)
    session.expire_all()


def _media(session: Session, path: Path) -> MediaFile | None:
    return session.scalar(select(MediaFile).where(MediaFile.path == str(path)))


def _slot(session: Session, path: Path) -> tuple[str, int, int]:
    media = _media(session, path)
    assert media is not None, path
    season = media.episode.season
    return season.series.title, season.number, media.episode.number


def _progress(session: Session, path: Path) -> float | None:
    media = _media(session, path)
    assert media is not None, path
    state = session.scalar(select(WatchState).where(WatchState.episode_id == media.episode_id))
    return None if state is None else state.position_seconds


def _watch(session: Session, path: Path, seconds: float) -> None:
    media = _media(session, path)
    assert media is not None, path
    record_watch(session, current_user(session), media.episode_id, position_seconds=seconds)
    session.commit()


def _mounted(monkeypatch: pytest.MonkeyPatch, share: Path) -> dict[str, Any]:
    """The share is required to be a cifs mount; the returned dict drives the mount table."""
    table: dict[str, Any] = {"id": 40, "fstype": "cifs"}

    def reader() -> str:
        return (
            "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"
            f"{table['id']} 1 0:50 / {share.as_posix()} rw - {table['fstype']} //nas/m rw\n"
        )

    monkeypatch.setattr(storage_module, "_required", (RequiredMount(share, "cifs"),))
    monkeypatch.setattr(storage_module, "_read_mount_table", reader)
    return table


def _generated(session: Session, media: MediaFile, data_dir: Path) -> list[Path]:
    """Lay down every kind of generated file for ``media`` and point the database at them."""
    mp4 = _touch(data_dir / "normalized" / f"{media.id}.mp4", b"x")
    variant = _touch(data_dir / "variants" / f"{media.id}-mp4-h264-aac.mp4", b"x")
    thumb = _touch(data_dir / "thumbnails" / f"{media.id}.jpg", b"x")
    assets = data_dir / "assets" / str(media.id)
    _touch(assets / "embedded.3.srt", b"x")
    media.normalized_path = str(mp4)
    media.episode.thumbnail_path = str(thumb)
    session.add(
        MediaVariant(
            media_file_id=media.id, recipe_id="mp4-h264-aac@1", path=str(variant),
            status=VariantStatus.READY, quality_score=80,
        )
    )
    session.commit()
    return [mp4, variant, thumb, assets]


# --- the two steps -----------------------------------------------------------------------


def test_a_deleted_file_is_marked_first_and_dropped_after_the_grace(
    tmp_path: Path, advance_clock: Clock
) -> None:
    root, data_dir = tmp_path / "lib", tmp_path / "data"
    gone = _touch(root / "Show" / "Show - 01.mkv")
    _touch(root / "Show" / "Show - 02.mkv")
    with _session() as session:
        library = _library(session, root)
        _scan(session, library, data_dir)
        _watch(session, gone, 456.0)
        media = _media(session, gone)
        assert media is not None
        generated = _generated(session, media, data_dir)

        gone.unlink()
        _scan(session, library, data_dir)  # the first look: only a mark
        marked = _media(session, gone)
        assert marked is not None and marked.missing_since is not None
        assert marked.missing_mount == ""  # no required mount here
        assert _progress(session, gone) == 456.0
        assert all(path.exists() for path in generated)

        advance_clock(MISSING_GRACE - MINUTE)
        _scan(session, library, data_dir)  # not yet
        assert _media(session, gone) is not None
        assert all(path.exists() for path in generated)

        advance_clock(MINUTE)
        _scan(session, library, data_dir)  # missing for the whole grace: gone for good
        assert _media(session, gone) is None
        assert session.scalar(select(WatchState)) is None
        assert session.scalar(select(MediaVariant)) is None
        assert not any(path.exists() for path in generated)


def test_a_file_back_within_the_grace_changes_nothing(
    tmp_path: Path, advance_clock: Clock
) -> None:
    root = tmp_path / "lib"
    away = _touch(root / "Show" / "Show - 01.mkv")
    parked = tmp_path / "parked.mkv"
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        _watch(session, away, 456.0)
        before = cast(MediaFile, _media(session, away)).id

        away.rename(parked)  # moved off for a while
        _scan(session, library)
        advance_clock(MISSING_GRACE - MINUTE)
        parked.rename(away)  # and back
        _scan(session, library)
        back = _media(session, away)
        assert back is not None and back.id == before and back.missing_since is None

        advance_clock(MISSING_GRACE)  # the old mark is gone: no clock left to run out
        _scan(session, library)
        assert _media(session, away) is not None
        assert _progress(session, away) == 456.0


# --- what resets the clock ---------------------------------------------------------------


def test_a_remount_restarts_the_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, advance_clock: Clock
) -> None:
    share = tmp_path / "share"
    root = share / "animek"
    gone = _touch(root / "Show" / "Show - 01.mkv")
    _touch(root / "Show" / "Show - 02.mkv")
    table = _mounted(monkeypatch, share)
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)

        gone.unlink()
        _scan(session, library)
        assert cast(MediaFile, _media(session, gone)).missing_mount == "40:cifs"

        advance_clock(MISSING_GRACE - 5 * MINUTE)
        table["id"] = 41  # the share was unmounted and mounted again
        _scan(session, library)
        assert cast(MediaFile, _media(session, gone)).missing_mount == "41:cifs"

        advance_clock(10 * MINUTE)  # past the first mark's grace, not the new one's
        _scan(session, library)
        assert _media(session, gone) is not None

        advance_clock(5 * MINUTE)
        _scan(session, library)
        assert _media(session, gone) is None


def test_an_outage_restarts_the_clock(tmp_path: Path, advance_clock: Clock) -> None:
    root = tmp_path / "lib"
    gone = _touch(root / "Show" / "Show - 01.mkv")
    _touch(root / "Show" / "Show - 02.mkv")
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)

        gone.unlink()
        _scan(session, library)
        advance_clock(MISSING_GRACE - 5 * MINUTE)
        root.rename(tmp_path / "lib-offline")  # the share drops out
        _scan(session, library)
        assert cast(MediaFile, _media(session, gone)).missing_since is None

        (tmp_path / "lib-offline").rename(root)  # back; the file is still gone
        advance_clock(10 * MINUTE)
        _scan(session, library)  # a fresh mark, not the old one run out
        assert _media(session, gone) is not None

        advance_clock(MISSING_GRACE)
        _scan(session, library)
        assert _media(session, gone) is None


@pytest.mark.parametrize("outage", ["unlisted", "wrong-mount", "walk-error"])
def test_an_unreachable_share_never_marks_or_drops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, advance_clock: Clock, outage: str
) -> None:
    share = tmp_path / "share"
    root = share / "animek"
    gone = _touch(root / "Show" / "Show - 01.mkv")
    _touch(root / "Show" / "Show - 02.mkv")
    table = _mounted(monkeypatch, share)
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        _watch(session, gone, 456.0)

        gone.unlink()
        if outage == "unlisted":
            root.rename(share / "elsewhere")
        elif outage == "wrong-mount":
            table["fstype"] = "ext4"  # the bare directory under a share that came off
        else:
            real_walk = os.walk

            def failing_walk(top: Any, onerror: Any = None, **kwargs: Any) -> Iterator[Any]:
                onerror(OSError("the share stopped answering half-way"))
                yield from real_walk(top, onerror=onerror, **kwargs)

            monkeypatch.setattr(os, "walk", failing_walk)
        for _ in range(3):
            _scan(session, library)
            advance_clock(MISSING_GRACE)

        kept = _media(session, gone)
        assert kept is not None and kept.missing_since is None
        assert _progress(session, gone) == 456.0


def test_a_scan_that_reset_the_clock_meanwhile_saves_the_record(
    tmp_path: Path, advance_clock: Clock
) -> None:
    """The drop is planned unlocked; if another scan cleared the mark before this one
    saves, the record stays (the mark it was planned on is re-checked under the lock)."""
    root = tmp_path / "lib"
    gone = _touch(root / "Show" / "Show - 01.mkv")
    _touch(root / "Show" / "Show - 02.mkv")
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        gone.unlink()
        _scan(session, library)
        advance_clock(MISSING_GRACE)

        plan = plan_scan(session, library, title_prober=lambda _p: None)
        media = _media(session, gone)
        assert media is not None and plan.doomed == [media.id]
        media.missing_since = None  # what another scan, seeing an outage, saved meanwhile
        session.commit()

        apply_scan(session, plan)
        session.commit()
        assert _media(session, gone) is not None
        assert plan.removed == []


# --- the ghost holds its place -----------------------------------------------------------


def test_a_missing_first_season_shifts_nothing_within_the_grace(tmp_path: Path) -> None:
    """The review's reproduction: the first season's folder briefly out of sight must not
    move the second season onto its number, nor merge their progress."""
    root = tmp_path / "lib"
    first = _touch(root / "Show" / "01 Arc A" / "Show - 01.mkv")
    second = _touch(root / "Show" / "02 Arc B" / "Show - 01.mkv")
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        _watch(session, first, 456.0)
        _watch(session, second, 123.0)

        first.parent.rename(tmp_path / "Arc A, parked")
        _scan(session, library)

        assert _slot(session, first) == ("Show", 1, 1)
        assert _slot(session, second) == ("Show", 2, 1)
        assert _progress(session, first) == 456.0
        assert _progress(session, second) == 123.0

        (tmp_path / "Arc A, parked").rename(first.parent)
        _scan(session, library)
        assert _slot(session, second) == ("Show", 2, 1)
        assert cast(MediaFile, _media(session, first)).missing_since is None


def test_an_unambiguous_rename_pairs_at_once_with_a_marked_file(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    old_name = _touch(root / "Show" / "Show - 01.mkv")
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        _watch(session, old_name, 456.0)
        record = cast(MediaFile, _media(session, old_name)).id

        old_name.unlink()
        _scan(session, library)  # marked
        new_name = _touch(old_name.with_name("Show - 01 v2.mkv"))
        _scan(session, library)  # the renamed file turns up a scan later

        renamed = _media(session, new_name)
        assert renamed is not None and renamed.id == record
        assert renamed.missing_since is None
        assert _media(session, old_name) is None
        assert _progress(session, new_name) == 456.0


def test_a_replacement_on_the_ghosts_episode_keeps_its_progress(
    tmp_path: Path, advance_clock: Clock
) -> None:
    """Owner's decision: the progress belongs to the episode. A different file landing on
    the same episode (say, a better release) while the old one is only marked joins that
    episode — and the episode keeps its progress once the old file is dropped."""
    root = tmp_path / "lib"
    old = _touch(root / "Show" / "Show - 01.mkv")
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        _watch(session, old, 456.0)
        old_id = cast(MediaFile, _media(session, old)).id

        old.unlink()
        _scan(session, library)
        replacement = _touch(root / "Show" / "BD" / "Show - 01.mkv")  # not a rename
        _scan(session, library)
        assert _slot(session, replacement) == ("Show", 1, 1)
        assert _progress(session, replacement) == 456.0

        advance_clock(MISSING_GRACE)
        _scan(session, library)
        assert _media(session, old) is None
        new = _media(session, replacement)
        assert new is not None and new.id != old_id
        assert _progress(session, replacement) == 456.0


def test_a_file_on_disk_comes_first_in_its_episode(tmp_path: Path) -> None:
    """Playback takes an episode's first file: never the one that is missing."""
    root = tmp_path / "lib"
    first = _touch(root / "Show" / "Show - 01 [A].mkv")
    other = _touch(root / "Show" / "Show - 01 [B].mkv")
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        a, b = _media(session, first), _media(session, other)
        assert a is not None and b is not None and a.episode_id == b.episode_id
        assert a.id < b.id

        first.unlink()
        _scan(session, library)
        episode = session.get(Episode, a.episode_id)
        assert episode is not None
        assert [media.path for media in episode.media_files] == [str(other), str(first)]


def test_an_old_trashed_original_is_never_marked_or_dropped(
    tmp_path: Path, advance_clock: Clock
) -> None:
    root = tmp_path / "lib"
    trashed = _touch(root / "Show" / "Show - 01.mkv")
    _touch(root / "Show" / "Show - 02.mkv")
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        media = _media(session, trashed)
        assert media is not None
        media.original_deleted = True
        session.commit()

        trashed.unlink()
        for _ in range(3):
            _scan(session, library)
            advance_clock(MISSING_GRACE)

        kept = _media(session, trashed)
        assert kept is not None and kept.missing_since is None


# --- the originals, over a whole cycle ---------------------------------------------------


@contextmanager
def _watching_originals(
    monkeypatch: pytest.MonkeyPatch, media_root: Path
) -> Iterator[list[str]]:
    """Every delete, move and replace Movora makes, recorded when it touches the media."""
    touched: list[str] = []
    root = media_root.resolve()

    def check(*paths: Any) -> None:
        for path in paths:
            resolved = Path(path).resolve()
            if resolved == root or resolved.is_relative_to(root):
                touched.append(str(resolved))

    def spy(owner: Any, name: str, arity: int) -> None:
        real = getattr(owner, name)

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            check(*args[:arity])
            return real(*args, **kwargs)

        patch.setattr(owner, name, wrapper)

    with monkeypatch.context() as patch:
        for owner, name, arity in (
            (Path, "unlink", 1), (Path, "rmdir", 1), (Path, "rename", 2),
            (Path, "replace", 2), (os, "remove", 1), (os, "unlink", 1), (os, "rmdir", 1),
            (os, "rename", 2), (os, "replace", 2), (shutil, "rmtree", 1),
            (shutil, "move", 2),
        ):
            spy(owner, name, arity)
        yield touched


def test_no_step_of_a_full_cycle_touches_an_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, advance_clock: Clock
) -> None:
    media = tmp_path / "media"
    gone = _touch(media / "Show" / "Show - 01.mkv")
    stays = _touch(media / "Show" / "Show - 02.mkv")
    parked = tmp_path / "parked.mkv"
    client = TestClient(create_app(Settings(database_path=tmp_path / "var" / "t.db")))
    factory = client.app.state.session_factory  # type: ignore[attr-defined]

    with _watching_originals(monkeypatch, media) as touched:
        library = client.post(
            "/api/libraries", json={"path": str(media), "name": "A", "kind": "anime"}
        ).json()
        series_id = client.get(f"/api/libraries/{library['id']}/series").json()[0]["id"]
        assert client.post(f"/api/series/{series_id}/normalize").status_code == 202
    with factory() as session:
        record = _media(session, gone)
        assert record is not None
        _generated(session, record, tmp_path / "var")

    def scan() -> None:
        with _watching_originals(monkeypatch, media) as seen:
            assert client.post(f"/api/libraries/{library['id']}/scan").status_code == 202
        touched.extend(seen)

    gone.rename(parked)  # out of sight...
    scan()
    parked.rename(gone)  # ...and back
    scan()
    gone.unlink()  # gone for good
    scan()
    advance_clock(MISSING_GRACE)
    scan()
    with factory() as session:
        assert _media(session, gone) is None
    with _watching_originals(monkeypatch, media) as seen:
        assert client.delete(f"/api/libraries/{library['id']}").status_code == 204
    touched.extend(seen)

    assert touched == []
    assert stays.exists()


# --- the migration -----------------------------------------------------------------------


def test_the_migration_keeps_every_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Native ADD COLUMN on a populated database: variants, tasks and every foreign key
    stay as they were (a table copy would rebuild media_file under them)."""
    database = tmp_path / "var" / "migrate.db"
    monkeypatch.setenv("MOVORA_DATABASE_PATH", str(database))
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parents[1] / "alembic"))
    command.upgrade(config, "a3b4c5d6e7f8")

    rows = {
        "library": "INSERT INTO library (id, path, name, kind) VALUES (1, '/m', 'A', 'ANIME')",
        "series": "INSERT INTO series (id, library_id, title) VALUES (1, 1, 'Show')",
        "season": "INSERT INTO season (id, series_id, number) VALUES (1, 1, 1)",
        "episode": "INSERT INTO episode (id, season_id, number) VALUES (1, 1, 1)",
        "media_file": "INSERT INTO media_file (id, episode_id, path, is_normalized)"
        " VALUES (1, 1, '/m/Show/Show - 01.mkv', 1)",
        "media_variant": "INSERT INTO media_variant (id, media_file_id, recipe_id, path, status)"
        " VALUES (1, 1, 'mp4-h264-aac@1', '/data/variants/1.mp4', 'READY')",
        "task": "INSERT INTO task (id, type, status, media_file_id)"
        " VALUES (1, 'NORMALIZE', 'DONE', 1)",
    }
    with sqlite3.connect(database) as connection:
        for statement in rows.values():
            connection.execute(statement)
    connection.close()

    command.upgrade(config, "head")

    with sqlite3.connect(database) as connection:
        for table in rows:
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone() == (1,)
        assert connection.execute(
            "SELECT path, is_normalized, missing_since, missing_mount FROM media_file"
        ).fetchone() == ("/m/Show/Show - 01.mkv", 1, None, None)
        assert connection.execute("SELECT media_file_id FROM media_variant").fetchone() == (1,)
        assert connection.execute("SELECT media_file_id FROM task").fetchone() == (1,)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    connection.close()

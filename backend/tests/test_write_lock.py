"""No combination of buttons and background work may end in "database is locked".

SQLite lets one writer at a time; everyone else waits (``busy_timeout``) and then gives up.
So the rule is: slow work — ffprobe/ffmpeg on the NAS, deleting files, the network — never
runs inside a write transaction, and whatever belongs together is saved in one short one.

The probe used throughout: a fresh connection to the same database file tries to take the
write lock with no patience at all (``BEGIN IMMEDIATE``, timeout 0). If it can't, someone is
holding the lock right now — and every slow call is wrapped to run that probe first.
"""

from __future__ import annotations

import shutil
import sqlite3
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from movora import artifacts as artifacts_module
from movora import compat as compat_module
from movora import device_variants as device_variants_module
from movora import normalize as normalize_module
from movora import scanner as scanner_module
from movora.api.app import create_app
from movora.config import Settings
from movora.db import base as db_base
from movora.db.base import create_db_engine, create_session_factory, init_db
from movora.db.models import (
    Device,
    Episode,
    JobStatus,
    Library,
    LibraryFolder,
    LibraryKind,
    MediaFile,
    MediaVariant,
    Season,
    Series,
    Task,
    TaskType,
    User,
    UserRole,
    VariantStatus,
)
from movora.domain import CapabilityProfile, ParsedFields, SeriesMetadata
from movora.intro import Markers
from movora.metadata import MetadataRegistry
from movora.watch import current_user, record_watch

FAST_BUSY_MS = 300  # how long our own connections wait for the lock in these tests


# --- the probe ------------------------------------------------------------------------


class LockProbe:
    """Records every slow call that ran while somebody held the write lock."""

    def __init__(self, database: Path) -> None:
        self.database = database
        self.violations: list[str] = []
        self.calls: list[str] = []

    def check(self, where: str) -> None:
        self.calls.append(where)
        other = sqlite3.connect(self.database, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        except sqlite3.OperationalError:
            self.violations.append(where)
        finally:
            other.close()

    def wrap(self, where: str, fn: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            self.check(where)
            return fn(*args, **kwargs)

        return wrapper


class HeldLock:
    """Another writer holding the write lock — like a request in the middle of a save."""

    def __init__(self, database: Path) -> None:
        self.connection = sqlite3.connect(database, timeout=5, check_same_thread=False)
        self.held = False

    def take(self) -> None:
        self.connection.execute("BEGIN IMMEDIATE")
        self.held = True

    def release(self) -> None:
        if self.held:
            self.connection.rollback()
            self.held = False

    def release_after(self, seconds: float) -> None:
        threading.Timer(seconds, self.release).start()


@pytest.fixture
def factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    monkeypatch.setattr(db_base, "BUSY_TIMEOUT_MS", FAST_BUSY_MS)
    monkeypatch.setattr(normalize_module, "_SAVE_DEADLINE_S", 10.0)
    engine = create_db_engine(tmp_path / "lock.db")
    init_db(engine)
    yield create_session_factory(engine)
    engine.dispose()


@pytest.fixture
def probe(tmp_path: Path) -> LockProbe:
    return LockProbe(tmp_path / "lock.db")


def _touch(path: Path, content: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _task(factory: sessionmaker[Session], **fields: Any) -> int:
    with factory() as session:
        task = Task(**fields)
        session.add(task)
        session.commit()
        return task.id


def _run(factory: sessionmaker[Session], task_id: int, tmp_path: Path) -> None:
    registry = MetadataRegistry(anime=_Provider(), movie=_Provider(), series=_Provider())
    normalize_module._process_task(factory, task_id, tmp_path / "data" / "normalized", registry)


def _status(factory: sessionmaker[Session], task_id: int) -> JobStatus:
    with factory() as session:
        task = session.get(Task, task_id)
        assert task is not None
        return task.status


class _Provider:
    def fetch(self, parsed: ParsedFields) -> SeriesMetadata | None:
        return None

    def with_language(self, lang: str) -> _Provider:
        return self

    def localize(self, external_id: str) -> None:
        return None


def _library(factory: sessionmaker[Session], root: Path) -> int:
    with factory() as session:
        library = Library(path=str(root), name="A", kind=LibraryKind.ANIME)
        session.add(library)
        session.commit()
        return library.id


def _one_episode(factory: sessionmaker[Session], tmp_path: Path, count: int = 1) -> list[int]:
    """A series with ``count`` episodes, each with a file on disk; returns media file ids."""
    with factory() as session:
        library = Library(path=str(tmp_path / "lib"), name="A", kind=LibraryKind.ANIME)
        series = Series(title="Show", library=library)
        season = Season(number=1, series=series)
        files = []
        for number in range(1, count + 1):
            episode = Episode(number=number, season=season)
            path = _touch(tmp_path / "lib" / "Show" / f"Show - {number:02d}.mkv", b"x")
            files.append(MediaFile(episode=episode, path=str(path)))
        session.add_all([library, series, season, *files])
        session.commit()
        return [media_file.id for media_file in files]


# --- every task type ---------------------------------------------------------------------


def test_scan_reads_titles_and_cleans_up_without_the_lock(
    tmp_path: Path,
    factory: sessionmaker[Session],
    probe: LockProbe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "lib"
    gone = [_touch(root / "Old" / f"Old - {n:02d}.mkv") for n in range(1, 5)]
    _touch(root / "Old" / "Old - 05.mkv")
    library_id = _library(factory, root)
    monkeypatch.setattr(
        scanner_module, "probe_container_title", probe.wrap("title", lambda _p: None)
    )
    _run(factory, _task(factory, type=TaskType.SCAN, library_id=library_id), tmp_path)

    # Four episodes vanish, each with generated files to clean up; a new show arrives.
    data = tmp_path / "data"
    with factory() as session:
        for path in gone:
            media = session.scalar(select(MediaFile).where(MediaFile.path == str(path)))
            assert media is not None
            _touch(data / "thumbnails" / f"{media.id}.jpg")
            _touch(data / "assets" / str(media.id) / "sub.vtt")
    for path in gone:
        path.unlink()
    _touch(root / "New" / "New - 01.mkv")
    monkeypatch.setattr(
        scanner_module, "unlink_paths", probe.wrap("unlink", artifacts_module.unlink_paths)
    )
    monkeypatch.setattr(shutil, "rmtree", probe.wrap("rmtree", shutil.rmtree))
    task_id = _task(factory, type=TaskType.SCAN, library_id=library_id)
    _run(factory, task_id, tmp_path)

    assert _status(factory, task_id) == JobStatus.DONE
    assert {"title", "unlink", "rmtree"} <= set(probe.calls)
    assert probe.violations == []
    assert not (data / "assets").exists() or not any((data / "assets").iterdir())


def test_metadata_fetches_everything_before_writing(
    tmp_path: Path,
    factory: sessionmaker[Session],
    probe: LockProbe,
) -> None:
    _one_episode(factory, tmp_path)

    class Probing:
        def fetch(self, parsed: ParsedFields) -> SeriesMetadata | None:
            probe.check("fetch")
            # Season counts make the save touch the seasons (queries -> autoflush), so a
            # translation fetched after them would run with the series already written.
            return SeriesMetadata(
                title="Show", external_id="1", provider="test", season_episode_counts=(1,)
            )

        def with_language(self, lang: str) -> Probing:
            return self

        def localize(self, external_id: str) -> None:
            probe.check("localize")
            return None

    from movora import enrich

    with factory() as session:
        library = session.scalars(select(Library)).one()
        enrich.enrich_library(session, library, Probing(), extra_languages=("hu",))
        session.commit()
    assert {"fetch", "localize"} <= set(probe.calls)
    assert probe.violations == []


def test_a_failed_translation_leaves_the_series_for_the_next_run(
    tmp_path: Path,
    factory: sessionmaker[Session],
) -> None:
    """Fetched first, saved together: a network error on the translations must not leave
    a matched series behind without them — no later run would ever revisit it."""
    _one_episode(factory, tmp_path)

    class Flaky:
        def __init__(self, failing: bool) -> None:
            self.failing = failing

        def fetch(self, parsed: ParsedFields) -> SeriesMetadata | None:
            return SeriesMetadata(title="Show", external_id="42", provider="test")

        def with_language(self, lang: str) -> Flaky:
            return self

        def localize(self, external_id: str) -> None:
            if self.failing:
                raise httpx.ConnectError("down")
            return None

    from movora import enrich

    with factory() as session:
        library = session.scalars(select(Library)).one()
        updated, failed = enrich.enrich_library(
            session,
            library,
            Flaky(True),
            extra_languages=("hu",),
        )
        assert (updated, failed) == (0, 1)
        assert session.scalars(select(Series)).one().external_id is None
        updated, failed = enrich.enrich_library(
            session,
            library,
            Flaky(False),
            extra_languages=("hu",),
        )
        assert (updated, failed) == (1, 0)
        assert session.scalars(select(Series)).one().external_id == "42"


def test_thumbnails_are_cut_without_the_lock(
    tmp_path: Path,
    factory: sessionmaker[Session],
    probe: LockProbe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _one_episode(factory, tmp_path, count=3)

    def extract(source: Path, out: Path) -> bool:
        _touch(out, b"jpg")
        return True

    monkeypatch.setattr(normalize_module, "extract_thumbnail", probe.wrap("thumb", extract))
    with factory() as session:
        library_id = session.scalars(select(Library.id)).one()
    task_id = _task(factory, type=TaskType.THUMBNAIL, library_id=library_id)
    _run(factory, task_id, tmp_path)
    assert _status(factory, task_id) == JobStatus.DONE
    assert len(probe.calls) == 3 and probe.violations == []


def _intro_season(factory: sessionmaker[Session], tmp_path: Path) -> tuple[int, int]:
    """Four episodes: three with matching outros already, one still to detect."""
    ids = _one_episode(factory, tmp_path, count=4)
    with factory() as session:
        for media_id in ids[1:]:
            media = session.get(MediaFile, media_id)
            assert media is not None
            episode = media.episode
            episode.intro_checked = True
            episode.outro_start, episode.outro_end = 1300.0, 1390.0
        session.commit()
    task_id = _task(factory, type=TaskType.INTRO, media_file_id=ids[0])
    return ids[0], task_id


def test_intro_detection_and_season_passes_run_without_the_lock(
    tmp_path: Path,
    factory: sessionmaker[Session],
    probe: LockProbe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    media_id, task_id = _intro_season(factory, tmp_path)
    found = Markers(intro_start=10.0, intro_end=100.0)
    monkeypatch.setattr(normalize_module, "detect_episode", probe.wrap("detect", lambda *_a: found))
    # The outro estimate reads the episode's duration: more I/O after the markers changed.
    monkeypatch.setattr(
        normalize_module, "intro_duration", probe.wrap("duration", lambda *_a: 1420.0)
    )
    _quiet_season_passes(monkeypatch, probe)
    _run(factory, task_id, tmp_path)

    assert _status(factory, task_id) == JobStatus.DONE
    assert {"detect", "duration"} <= set(probe.calls)
    assert probe.violations == []
    with factory() as session:
        episode = cast_episode(session, media_id)
        assert (episode.intro_start, episode.intro_end) == (10.0, 100.0)
        assert episode.outro_start == 1300.0  # estimated from the three siblings
        assert episode.intro_checked and episode.detect_attempts == 1


def _quiet_season_passes(monkeypatch: pytest.MonkeyPatch, probe: LockProbe | None) -> None:
    """The season passes re-match and hunt themes by fingerprint (ffmpeg): probed fakes."""
    for name in ("intro_segment", "outro_segment", "hunt_theme"):
        fake: Callable[..., Any] = lambda *_a, **_k: None  # noqa: E731
        monkeypatch.setattr(normalize_module, name, probe.wrap(name, fake) if probe else fake)


def cast_episode(session: Session, media_id: int) -> Episode:
    media = session.get(MediaFile, media_id)
    assert media is not None
    return media.episode


def test_normalize_and_trash_run_without_the_lock(
    tmp_path: Path,
    factory: sessionmaker[Session],
    probe: LockProbe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (media_id,) = _one_episode(factory, tmp_path)
    with factory() as session:
        from movora import settings_store

        settings_store.set_bool(session, settings_store.DELETE_ORIGINAL, True)
        session.commit()
    out = tmp_path / "data" / "normalized" / f"{media_id}.mp4"

    def transcode(media_file: MediaFile, *_a: Any, **_k: Any) -> tuple[Path, str | None]:
        _touch(out, b"mp4")
        return out, "fp"

    monkeypatch.setattr(normalize_module, "should_normalize", probe.wrap("probe", lambda _m: True))
    monkeypatch.setattr(normalize_module, "transcode_web", probe.wrap("ffmpeg", transcode))
    monkeypatch.setattr(
        normalize_module, "preserve_embedded_assets", probe.wrap("assets", lambda *_a: None)
    )
    trashed: list[str] = []
    monkeypatch.setattr(normalize_module, "send2trash", probe.wrap("trash", trashed.append))
    task_id = _task(factory, type=TaskType.NORMALIZE, media_file_id=media_id)
    _run(factory, task_id, tmp_path)

    assert _status(factory, task_id) == JobStatus.DONE
    assert {"probe", "ffmpeg", "assets", "trash"} <= set(probe.calls)
    assert probe.violations == []
    with factory() as session:
        media = session.get(MediaFile, media_id)
        assert media is not None and media.normalized_path == str(out) and media.original_deleted
        assert session.scalar(select(MediaVariant).where(MediaVariant.media_file_id == media_id))


TV = CapabilityProfile(video_codecs=("h264",), audio_codecs=("aac",), containers=("mp4",))
HI10P = {
    "video_codec": "h264",
    "video_pix_fmt": "yuv420p10le",
    "audio_codec": "aac",
    "audio_channels": 2,
    "duration": "10",
}


def test_a_device_variant_is_built_without_the_lock(
    tmp_path: Path,
    factory: sessionmaker[Session],
    probe: LockProbe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (media_id,) = _one_episode(factory, tmp_path)

    def transcode(_ffmpeg: str, _src: Path, _args: Any, output: Path, *_a: Any, **_k: Any) -> None:
        _touch(output, b"mp4")

    monkeypatch.setattr(normalize_module, "_device_profile_for_task", lambda *_a: TV)
    monkeypatch.setattr(
        normalize_module, "probe_media", probe.wrap("probe", lambda _p: dict(HI10P))
    )
    monkeypatch.setattr(normalize_module, "detect_h264_encoder", lambda: "libx264")
    monkeypatch.setattr(shutil, "which", lambda _name: "ffmpeg")
    monkeypatch.setattr(normalize_module, "_ffmpeg_transcode", probe.wrap("ffmpeg", transcode))
    monkeypatch.setattr(normalize_module, "fingerprint", probe.wrap("stat", lambda _p: "fp"))
    task_id = _task(factory, type=TaskType.PREPARE_VARIANT, media_file_id=media_id)
    _run(factory, task_id, tmp_path)

    assert _status(factory, task_id) == JobStatus.DONE
    assert {"probe", "ffmpeg", "stat"} <= set(probe.calls)
    assert probe.violations == []
    with factory() as session:
        assert session.scalar(select(MediaVariant).where(MediaVariant.media_file_id == media_id))


def test_subtitles_are_warmed_without_the_lock(
    tmp_path: Path,
    factory: sessionmaker[Session],
    probe: LockProbe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from movora.subtitles.tracks import SubtitleTrackInfo

    (media_id,) = _one_episode(factory, tmp_path)
    track = SubtitleTrackInfo(id="embedded:2:ass", label="JP", language="jpn", fmt="ass")
    monkeypatch.setattr(
        normalize_module, "discover_tracks_cached", probe.wrap("tracks", lambda _p: [track])
    )
    monkeypatch.setattr(
        normalize_module,
        "load_subtitle",
        probe.wrap("demux", lambda *_a, **_k: ("WEBVTT\n\n", "ass")),
    )
    task_id = _task(factory, type=TaskType.SUBTITLES, media_file_id=media_id)
    _run(factory, task_id, tmp_path)
    assert _status(factory, task_id) == JobStatus.DONE
    assert {"tracks", "demux"} <= set(probe.calls)
    assert probe.violations == []


# --- request paths -----------------------------------------------------------------------


def _device_series(
    factory: sessionmaker[Session], tmp_path: Path, count: int
) -> tuple[int, int, list[int]]:
    ids = _one_episode(factory, tmp_path, count=count)
    with factory() as session:
        user = User(username="u", password_hash="", role=UserRole.ADMIN)
        device = Device(user=user, name="TV", token_hash="t")
        session.add_all([user, device])
        session.commit()
        series_id = session.scalars(select(Series.id)).one()
        return device.id, series_id, ids


def test_prefetch_and_codec_backfill_probe_without_the_lock(
    tmp_path: Path,
    factory: sessionmaker[Session],
    probe: LockProbe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device_id, series_id, ids = _device_series(factory, tmp_path, 3)
    monkeypatch.setattr(
        device_variants_module, "probe_media", probe.wrap("prefetch", lambda _p: dict(HI10P))
    )
    with factory() as session:
        episode = cast_episode(session, ids[0])
        device_variants_module.ensure_device_variants(session, TV, device_id, episode, ahead=2)
    assert probe.calls.count("prefetch") == 3 and probe.violations == []

    with factory() as session:
        for media in session.scalars(select(MediaFile)):
            media.video_codec = media.audio_codec = None
        session.commit()
    monkeypatch.setattr(compat_module, "probe_media", probe.wrap("codecs", lambda _p: dict(HI10P)))
    device_variants_module.populate_series_codecs(factory, series_id)
    assert probe.calls.count("codecs") == 3 and probe.violations == []


def test_rotation_deletes_variant_files_after_the_commit(
    tmp_path: Path,
    factory: sessionmaker[Session],
    probe: LockProbe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, ids = _device_series(factory, tmp_path, 4)
    with factory() as session:
        for media_id in ids[2:]:  # episodes 3 and 4 fall out of the window
            path = _touch(tmp_path / "variants" / f"{media_id}.mp4", b"v")
            session.add(
                MediaVariant(
                    media_file_id=media_id,
                    recipe_id="mp4-h264-aac@1x",
                    path=str(path),
                    status=VariantStatus.READY,
                    quality_score=80,
                )
            )
        session.commit()
    real_unlink = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        probe.check(f"unlink {self.name}")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    with factory() as session:
        episode = cast_episode(session, ids[0])
        removed = device_variants_module.enforce_retention(
            session, episode.season.series, episode, ahead=1, behind=0
        )
    assert removed == 2
    assert len(probe.calls) == 2 and probe.violations == []


def test_a_codec_save_that_loses_the_race_leaves_the_session_usable(
    tmp_path: Path,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (media_id,) = _one_episode(factory, tmp_path)
    monkeypatch.setattr(compat_module, "probe_media", lambda _p: dict(HI10P))
    other = HeldLock(tmp_path / "lock.db")
    with factory() as session:
        media = session.get(MediaFile, media_id)
        assert media is not None
        other.take()
        try:
            streams = compat_module.source_streams(session, media)
        finally:
            other.release()
        assert streams.video_pix_fmt == "yuv420p10le"  # the probed values, unsaved
        # No PendingRollbackError: the session carries on (the playback request does).
        assert session.get(MediaFile, media_id) is not None


# --- delete_original: the trash can't be undone -------------------------------------------


def _normalized(factory: sessionmaker[Session], tmp_path: Path) -> tuple[int, Path]:
    (media_id,) = _one_episode(factory, tmp_path)
    with factory() as session:
        media = session.get(MediaFile, media_id)
        assert media is not None
        media.normalized_path = str(_touch(tmp_path / "data" / "normalized" / f"{media_id}.mp4"))
        session.commit()
        return media_id, Path(media.path)


def _deleted_flag(factory: sessionmaker[Session], media_id: int) -> bool:
    with factory() as session:
        media = session.get(MediaFile, media_id)
        assert media is not None
        return media.original_deleted


def test_no_trash_without_a_saved_intent(
    tmp_path: Path,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    media_id, source = _normalized(factory, tmp_path)
    trashed: list[str] = []
    monkeypatch.setattr(normalize_module, "preserve_embedded_assets", lambda *_a: None)
    monkeypatch.setattr(normalize_module, "send2trash", trashed.append)
    other = HeldLock(tmp_path / "lock.db")
    other.take()  # the intent can't be saved
    try:
        normalize_module._delete_original(factory, media_id, tmp_path / "assets")
    finally:
        other.release()
    assert trashed == [] and source.exists() and not _deleted_flag(factory, media_id)


def test_a_failed_trash_puts_the_flag_back(
    tmp_path: Path,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    media_id, source = _normalized(factory, tmp_path)
    monkeypatch.setattr(normalize_module, "preserve_embedded_assets", lambda *_a: None)

    def refuse(_path: str) -> None:
        raise OSError("trash unavailable")

    monkeypatch.setattr(normalize_module, "send2trash", refuse)
    normalize_module._delete_original(factory, media_id, tmp_path / "assets")
    assert source.exists() and not _deleted_flag(factory, media_id)


def test_a_half_finished_trash_heals_and_loses_nothing(
    tmp_path: Path,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Intent saved, trash failed, and putting the flag back lost a race too: the next scan
    finds the original on disk and sets it right; record and mp4 both survive."""
    media_id, source = _normalized(factory, tmp_path)
    monkeypatch.setattr(normalize_module, "preserve_embedded_assets", lambda *_a: None)
    other = HeldLock(tmp_path / "lock.db")

    def refuse_and_block(_path: str) -> None:
        other.take()  # someone else is writing when the flag should go back
        raise OSError("trash unavailable")

    monkeypatch.setattr(normalize_module, "send2trash", refuse_and_block)
    try:
        normalize_module._delete_original(factory, media_id, tmp_path / "assets")
    finally:
        other.release()
    assert _deleted_flag(factory, media_id)  # stuck half-way

    monkeypatch.setattr(scanner_module, "probe_container_title", lambda _p: None)
    with factory() as session:
        library_id = session.scalars(select(Library.id)).one()
    _run(factory, _task(factory, type=TaskType.SCAN, library_id=library_id), tmp_path)
    assert not _deleted_flag(factory, media_id)
    with factory() as session:
        media = session.get(MediaFile, media_id)
        assert media is not None and Path(str(media.normalized_path)).is_file()
    assert source.exists()


# --- the worker's final save ------------------------------------------------------------


def test_intro_markers_and_done_are_saved_together_after_a_lost_race(
    tmp_path: Path,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    media_id, task_id = _intro_season(factory, tmp_path)
    other = HeldLock(tmp_path / "lock.db")
    found = Markers(intro_start=5.0, intro_end=95.0)

    def detect(*_a: Any) -> Markers:
        other.take()  # a request starts writing just as detection finishes...
        other.release_after(1.0)  # ...and lets go a moment later
        return found

    monkeypatch.setattr(normalize_module, "detect_episode", detect)
    monkeypatch.setattr(normalize_module, "intro_duration", lambda *_a: 1420.0)
    _quiet_season_passes(monkeypatch, None)
    _run(factory, task_id, tmp_path)

    assert _status(factory, task_id) == JobStatus.DONE
    with factory() as session:
        episode = cast_episode(session, media_id)
        assert (episode.intro_start, episode.intro_end) == (5.0, 95.0)


@pytest.mark.parametrize("fails", [False, True])
def test_a_scan_never_stays_running_after_a_lost_race(
    tmp_path: Path,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    fails: bool,
) -> None:
    root = tmp_path / "lib"
    _touch(root / "Show" / "Show - 01.mkv")
    library_id = _library(factory, root)
    other = HeldLock(tmp_path / "lock.db")

    def title(_path: Path) -> str | None:
        other.take()
        other.release_after(1.0)
        if fails:
            raise OSError("the NAS went away")
        return None

    monkeypatch.setattr(scanner_module, "probe_container_title", title)
    task_id = _task(factory, type=TaskType.SCAN, library_id=library_id)
    _run(factory, task_id, tmp_path)
    assert _status(factory, task_id) == (JobStatus.PENDING if fails else JobStatus.DONE)


# --- folder changes while a scan is planning ----------------------------------------------


def _client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(Settings(database_path=tmp_path / "lock.db")))


def test_a_folder_taken_out_mid_scan_is_never_indexed_again(
    tmp_path: Path,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disk_a, disk_b = tmp_path / "a", tmp_path / "b"
    _touch(disk_a / "Alpha" / "Alpha - 01.mkv")
    client = _client(tmp_path)
    library = client.post(
        "/api/libraries", json={"path": str(disk_a), "name": "A", "kind": "anime"}
    ).json()
    _touch(disk_b / "Beta" / "Beta - 01.mkv")
    folder = client.post(
        f"/api/libraries/{library['id']}/folders", json={"path": str(disk_b)}
    ).json()
    folder_id = folder["extra_folders"][0]["id"]
    _touch(disk_b / "Beta" / "Beta - 02.mkv")  # makes the next scan read a title on disk b

    removed: list[bool] = []

    def title(path: Path) -> str | None:
        if not removed and "Beta" in path.name:
            removed.append(True)  # while this scan reads titles, the folder is taken out
            assert (
                client.delete(f"/api/libraries/{library['id']}/folders/{folder_id}").status_code
                == 200
            )
        return None

    monkeypatch.setattr(scanner_module, "probe_container_title", title)
    _run(factory, _task(factory, type=TaskType.SCAN, library_id=library["id"]), tmp_path)

    assert removed
    with factory() as session:
        paths = list(session.scalars(select(MediaFile.path)))
        assert not any("Beta" in path for path in paths)
        assert session.get(Library, library["id"]).rescan_requested is False  # type: ignore[union-attr]


def test_a_folder_taken_out_and_put_back_mid_scan_is_planned_afresh(
    tmp_path: Path,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disk_a, disk_b = tmp_path / "a", tmp_path / "b"
    _touch(disk_a / "Alpha" / "Alpha - 01.mkv")
    client = _client(tmp_path)
    library = client.post(
        "/api/libraries", json={"path": str(disk_a), "name": "A", "kind": "anime"}
    ).json()
    _touch(disk_b / "Beta" / "Beta - 01.mkv")
    url = f"/api/libraries/{library['id']}/folders"
    folder_id = client.post(url, json={"path": str(disk_b)}).json()["extra_folders"][0]["id"]
    _touch(disk_b / "Beta" / "Beta - 02.mkv")

    swapped: list[bool] = []

    def title(path: Path) -> str | None:
        if not swapped and "Beta" in path.name:
            swapped.append(True)  # out and back in, on the same path, within one title read
            assert client.delete(f"{url}/{folder_id}").status_code == 200
            assert client.post(url, json={"path": str(disk_b)}).status_code == 201
        return None

    monkeypatch.setattr(scanner_module, "probe_container_title", title)
    _run(factory, _task(factory, type=TaskType.SCAN, library_id=library["id"]), tmp_path)

    with factory() as session:
        beta = sorted(path for path in session.scalars(select(MediaFile.path)) if "Beta" in path)
        assert [Path(path).name for path in beta] == ["Beta - 01.mkv", "Beta - 02.mkv"]
        for media in session.scalars(select(MediaFile)):
            assert media.episode is not None  # no record left pointing at a dropped row
        folders = list(session.scalars(select(LibraryFolder)))
        assert len(folders) == 1


# --- the combination: buttons pressed while a scan is busy --------------------------------


def test_every_button_answers_while_a_scan_reads_the_nas(
    tmp_path: Path,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    roots = [tmp_path / name for name in ("anime", "films", "series")]
    for root in roots:
        _touch(root / "Show" / "Show - 01.mkv")
    client = _client(tmp_path)
    ids = [
        client.post(
            "/api/libraries", json={"path": str(root), "name": root.name, "kind": "anime"}
        ).json()["id"]
        for root in roots
    ]
    _touch(roots[0] / "Show" / "Show - 02.mkv")  # the next scan of library 1 reads a title
    extra = _touch(tmp_path / "extra" / "Extra" / "Extra - 01.mkv").parent.parent

    reading = threading.Event()
    release = threading.Event()

    def title(path: Path) -> str | None:
        if path.name == "Show - 02.mkv" and not reading.is_set():
            reading.set()
            assert release.wait(30)  # the NAS is slow to answer
        return None

    monkeypatch.setattr(scanner_module, "probe_container_title", title)
    with factory() as session:
        normalize_module.enqueue_scan(session, ids[0])
    registry = client.app.state.metadata_provider  # type: ignore[attr-defined]
    worker = threading.Thread(
        target=normalize_module.run_worker,
        args=(factory, tmp_path / "data" / "normalized", registry),
    )
    worker.start()
    try:
        assert reading.wait(30)
        # Every button, while the scan waits on the disk — none may fail or hang.
        answers = [
            *(client.post(f"/api/libraries/{library_id}/scan").status_code for library_id in ids),
            client.post(f"/api/libraries/{ids[1]}/folders", json={"path": str(extra)}).status_code,
        ]
        folder_id = client.get("/api/libraries").json()[1]["extra_folders"][0]["id"]
        answers.append(client.delete(f"/api/libraries/{ids[1]}/folders/{folder_id}").status_code)
        answers.append(client.patch("/api/settings", json={"auto_scan": False}).status_code)
        assert all(200 <= code < 300 for code in answers), answers
    finally:
        release.set()
        worker.join(60)
    assert not worker.is_alive()

    with factory() as session:
        scans = list(session.scalars(select(Task).where(Task.type == TaskType.SCAN)))
        assert scans and all(task.status == JobStatus.DONE for task in scans)
        assert not any(session.scalars(select(Library.rescan_requested)))
        paths = list(session.scalars(select(MediaFile.path)))
        assert not any("Extra" in path for path in paths)  # its folder was taken out again
        assert any(path.endswith("Show - 02.mkv") for path in paths)


def test_watch_history_survives_the_worker_rework(
    tmp_path: Path,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain rescan through the worker keeps progress where it was."""
    root = tmp_path / "lib"
    path = _touch(root / "Show" / "Show - 01.mkv")
    library_id = _library(factory, root)
    monkeypatch.setattr(scanner_module, "probe_container_title", lambda _p: None)
    _run(factory, _task(factory, type=TaskType.SCAN, library_id=library_id), tmp_path)
    with factory() as session:
        media = session.scalar(select(MediaFile).where(MediaFile.path == str(path)))
        assert media is not None
        record_watch(session, current_user(session), media.episode_id, position_seconds=77.0)
        session.commit()
    _run(factory, _task(factory, type=TaskType.SCAN, library_id=library_id), tmp_path)
    with factory() as session:
        media = session.scalar(select(MediaFile).where(MediaFile.path == str(path)))
        assert media is not None
        from movora.db.models import WatchState

        state = session.scalar(select(WatchState).where(WatchState.episode_id == media.episode_id))
        assert state is not None and state.position_seconds == 77.0


# --- a run's result belongs to that run only ---------------------------------------------


def test_a_cancelled_runs_result_never_lands_on_a_new_task(
    tmp_path: Path,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The intro run is cancelled (its row deleted) and SQLite hands the freed id to a new
    thumbnail task: the old run's markers and DONE must not land on it."""
    media_id, task_id = _intro_season(factory, tmp_path)

    def detect(*_a: Any) -> Markers:
        with factory() as session:
            task = session.get(Task, task_id)
            assert task is not None
            library_id = session.scalars(select(Library.id)).one()
            session.delete(task)  # cancelled from the Tasks view
            session.flush()
            session.add(Task(id=task_id, type=TaskType.THUMBNAIL, library_id=library_id))
            session.commit()
        return Markers(intro_start=1.0, intro_end=90.0)

    monkeypatch.setattr(normalize_module, "detect_episode", detect)
    monkeypatch.setattr(normalize_module, "intro_duration", lambda *_a: 1420.0)
    _quiet_season_passes(monkeypatch, None)
    _run(factory, task_id, tmp_path)

    with factory() as session:
        task = session.get(Task, task_id)
        assert task is not None and task.type == TaskType.THUMBNAIL
        assert task.status == JobStatus.PENDING  # still to run, not marked done
        assert cast_episode(session, media_id).intro_end is None


def test_a_task_never_stays_running_even_when_saving_loses_for_a_long_while(
    tmp_path: Path,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the result's deadline the run is recorded as failed — and that last word keeps
    trying until it lands, so the task goes back to the queue instead of hanging RUNNING."""
    monkeypatch.setattr(normalize_module, "_SAVE_DEADLINE_S", 0.5)
    _, task_id = _intro_season(factory, tmp_path)
    other = HeldLock(tmp_path / "lock.db")

    def detect(*_a: Any) -> Markers:
        other.take()
        other.release_after(3.0)  # outlasts the result's deadline
        return Markers(intro_start=1.0, intro_end=90.0)

    monkeypatch.setattr(normalize_module, "detect_episode", detect)
    monkeypatch.setattr(normalize_module, "intro_duration", lambda *_a: 1420.0)
    _quiet_season_passes(monkeypatch, None)
    _run(factory, task_id, tmp_path)

    with factory() as session:
        task = session.get(Task, task_id)
        assert task is not None
        assert task.status == JobStatus.PENDING and task.attempts == 1
        assert "database busy" in (task.message or "")


def test_post_scan_follow_ups_are_saved_with_the_scan(
    tmp_path: Path,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Saved apart, a lost race after the scan's commit dropped the new file's normalize for
    good (the next scan finds nothing new). Saved together, they land together."""
    from movora import settings_store

    root = tmp_path / "lib"
    _touch(root / "Show" / "Show - 01.mkv")
    library_id = _library(factory, root)
    with factory() as session:
        settings_store.set_bool(session, settings_store.AUTO_NORMALIZE, True)
        session.commit()
    monkeypatch.setattr(scanner_module, "probe_container_title", lambda _p: None)
    _run(factory, _task(factory, type=TaskType.SCAN, library_id=library_id), tmp_path)

    late = _touch(root / "Show" / "Show - 02.mkv")
    other = HeldLock(tmp_path / "lock.db")
    real_cleanup = scanner_module.remove_scan_artifacts

    def cleanup_while_someone_writes(plan: Any) -> None:
        # Right after the scan's commit a writer takes the lock — exactly when follow-ups
        # saved on their own would be queued.
        other.take()
        other.release_after(1.0)
        real_cleanup(plan)

    monkeypatch.setattr(normalize_module, "remove_scan_artifacts", cleanup_while_someone_writes)
    task_id = _task(factory, type=TaskType.SCAN, library_id=library_id)
    _run(factory, task_id, tmp_path)

    assert _status(factory, task_id) == JobStatus.DONE
    with factory() as session:
        media = session.scalar(select(MediaFile).where(MediaFile.path == str(late)))
        assert media is not None
        normalize = session.scalar(
            select(Task).where(Task.type == TaskType.NORMALIZE, Task.media_file_id == media.id)
        )
        assert normalize is not None and normalize.status == JobStatus.PENDING


def test_the_run_check_and_the_save_cannot_be_split(
    tmp_path: Path,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the save has checked that the row is still this run's, nobody can replace the
    row before the commit: the check is the first write and holds the lock."""
    _, task_id = _intro_season(factory, tmp_path)
    monkeypatch.setattr(normalize_module, "detect_episode", lambda *_a: Markers())
    monkeypatch.setattr(normalize_module, "intro_duration", lambda *_a: None)
    _quiet_season_passes(monkeypatch, None)
    real_mark_done = normalize_module._mark_done
    attempts: list[str] = []

    def mark_done_while_someone_replaces_the_task(task: Task, message: str | None = None) -> None:
        other = sqlite3.connect(tmp_path / "lock.db", timeout=0)
        try:
            other.execute("DELETE FROM task WHERE id = ?", (task_id,))
            other.commit()
            attempts.append("replaced")
        except sqlite3.OperationalError:
            attempts.append("blocked")
        finally:
            other.close()
        real_mark_done(task, message)

    monkeypatch.setattr(normalize_module, "_mark_done", mark_done_while_someone_replaces_the_task)
    _run(factory, task_id, tmp_path)

    assert attempts == ["blocked"]
    assert _status(factory, task_id) == JobStatus.DONE


def test_progress_and_pid_never_land_on_a_replacement_task(
    tmp_path: Path,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (media_id,) = _one_episode(factory, tmp_path)
    task_id = _task(factory, type=TaskType.NORMALIZE, media_file_id=media_id)

    def transcode(
        media_file: MediaFile,
        *_a: Any,
        on_progress: Callable[[int, int | None], None],
        on_start: Callable[[int], None],
        **_k: Any,
    ) -> tuple[Path, str | None]:
        with factory() as session:  # cancelled, and the id handed to a new task
            task = session.get(Task, task_id)
            assert task is not None
            library_id = session.scalars(select(Library.id)).one()
            session.delete(task)
            session.flush()
            session.add(Task(id=task_id, type=TaskType.THUMBNAIL, library_id=library_id))
            session.commit()
        on_start(4321)  # the old transcode reports in...
        on_progress(50, 10)
        raise AssertionError("a replaced run must stop at its first report")

    monkeypatch.setattr(normalize_module, "should_normalize", lambda _m: True)
    monkeypatch.setattr(normalize_module, "detect_h264_encoder", lambda: "libx264")
    monkeypatch.setattr(normalize_module, "transcode_web", transcode)
    _run(factory, task_id, tmp_path)

    with factory() as session:
        task = session.get(Task, task_id)
        assert task is not None and task.type == TaskType.THUMBNAIL
        assert (task.status, task.progress, task.pid) == (JobStatus.PENDING, 0, None)


def test_a_database_that_rejects_writes_stops_the_worker_instead_of_spinning(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    """Endless retrying is for a lock that will be released. A read-only database never
    will: the worker has to stop, not hold the queue forever."""
    from sqlalchemy import create_engine

    task_id = _task(factory, type=TaskType.THUMBNAIL)
    read_only = create_engine(
        f"sqlite:///file:{(tmp_path / 'lock.db').as_posix()}?mode=ro&uri=true"
    )
    worker = threading.Thread(
        target=normalize_module.run_worker,
        args=(create_session_factory(read_only), tmp_path / "data" / "normalized", None),
        daemon=True,  # a spinning worker must not keep the test process alive
    )
    worker.start()
    worker.join(15)
    assert not worker.is_alive()
    assert _status(factory, task_id) == JobStatus.PENDING
    read_only.dispose()


def test_an_orphaned_running_task_is_picked_up_again_without_a_restart(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    """A run that could not record its end (the database refused writes mid-save) leaves
    its task RUNNING. With one worker, a worker taking the lock knows no task is running,
    so it puts such a row back in the queue — and a late save from the old run can't land."""
    library_id = _library(factory, tmp_path / "lib")
    task_id = _task(
        factory,
        type=TaskType.THUMBNAIL,
        library_id=library_id,
        status=JobStatus.RUNNING,
        run_token="an-earlier-run",
    )
    normalize_module.run_worker(factory, tmp_path / "data" / "normalized", None)  # type: ignore[arg-type]
    assert _status(factory, task_id) == JobStatus.DONE


def test_requeueing_orphans_waits_out_a_lock_instead_of_stopping_the_worker(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    library_id = _library(factory, tmp_path / "lib")
    task_id = _task(
        factory,
        type=TaskType.THUMBNAIL,
        library_id=library_id,
        status=JobStatus.RUNNING,
        run_token="an-earlier-run",
    )
    other = HeldLock(tmp_path / "lock.db")
    other.take()  # a request is writing just as the worker starts
    other.release_after(1.0)
    normalize_module.run_worker(factory, tmp_path / "data" / "normalized", None)  # type: ignore[arg-type]
    assert _status(factory, task_id) == JobStatus.DONE


# --- review round 2 ---------------------------------------------------------------------


def test_a_trash_while_removing_a_folder_never_costs_the_mp4(
    tmp_path: Path, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker trashing an original right after the request checked for local-only
    copies would leave the request deleting the mp4 -- the only copy -- unconfirmed."""

    disk_a, disk_b = tmp_path / "a", tmp_path / "b"
    _touch(disk_a / "Alpha" / "Alpha - 01.mkv")
    original = _touch(disk_b / "Beta" / "Beta - 01.mkv")
    client = _client(tmp_path)
    library = client.post(
        "/api/libraries", json={"path": str(disk_a), "name": "A", "kind": "anime"}
    ).json()
    url = f"/api/libraries/{library['id']}/folders"
    folder_id = client.post(url, json={"path": str(disk_b)}).json()["extra_folders"][0]["id"]
    with factory() as session:
        media = session.scalar(select(MediaFile).where(MediaFile.path == str(original.resolve())))
        assert media is not None
        media_id = media.id
        media.normalized_path = str(_touch(tmp_path / "data" / "normalized" / f"{media_id}.mp4"))
        session.commit()

    trashed: list[str] = []
    monkeypatch.setattr(normalize_module, "preserve_embedded_assets", lambda *_a: None)
    monkeypatch.setattr(normalize_module, "send2trash", trashed.append)
    from movora.artifacts import copies_on_disk as real_check

    raced: list[bool] = []

    def check_while_the_worker_trashes(state: Any) -> bool:
        if not raced:
            raced.append(True)  # the worker's delete_original, right now
            normalize_module._delete_original(factory, media_id, tmp_path / "assets")
        return real_check(state)

    monkeypatch.setattr("movora.api.routes.copies_on_disk", check_while_the_worker_trashes)
    # The trash landed between the check and the delete: the request sees its copy state
    # change under the lock, decides again, and now asks for the confirmation.
    response = client.delete(f"{url}/{folder_id}")
    assert raced
    assert response.status_code == 409
    assert response.json()["detail"] == {"code": "local_copies", "count": 1}
    assert (tmp_path / "data" / "normalized" / f"{media_id}.mp4").exists()


def test_a_file_back_during_title_reads_keeps_its_entry(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    """A file missing at the walk but back before the save (a share remounting while the
    titles are read) must not lose its entry and its watch history."""
    from movora.db.models import WatchState
    from movora.scanner import scan_library

    root = tmp_path / "lib"
    returning = _touch(root / "Show" / "Show - 01.mkv")
    _touch(root / "Show" / "Show - 02.mkv")
    library_id = _library(factory, root)
    with factory() as session:
        library = session.get(Library, library_id)
        assert library is not None
        scan_library(session, library, title_prober=lambda _p: None)
        media = session.scalar(select(MediaFile).where(MediaFile.path == str(returning)))
        assert media is not None
        record_watch(session, current_user(session), media.episode_id, position_seconds=456.0)
        session.commit()

        aside = returning.rename(tmp_path / "aside.mkv")
        _touch(root / "Show" / "Show - 03.mkv")  # a new file: the scan reads its title
        put_back: list[bool] = []

        def title(_path: Path) -> str | None:
            if not put_back:
                put_back.append(True)
                aside.rename(returning)  # back while the titles are being read
            return None

        scan_library(session, library, title_prober=title)

        media = session.scalar(select(MediaFile).where(MediaFile.path == str(returning)))
        assert media is not None
        state = session.scalar(select(WatchState).where(WatchState.episode_id == media.episode_id))
        assert state is not None and state.position_seconds == 456.0


def test_adding_a_folder_always_raises_the_rescan_request(
    tmp_path: Path, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request had read the flag as set; the worker cleared it meanwhile. An ORM
    assignment of the same value would then send nothing: folder saved, request lost."""
    from movora.api import routes as routes_module

    disk_a, disk_b = tmp_path / "a", tmp_path / "b"
    _touch(disk_a / "Alpha" / "Alpha - 01.mkv")
    _touch(disk_b / "Beta" / "Beta - 01.mkv")
    client = _client(tmp_path)
    library = client.post(
        "/api/libraries", json={"path": str(disk_a), "name": "A", "kind": "anime"}
    ).json()
    with factory() as session:
        row = session.get(Library, library["id"])
        assert row is not None
        row.rescan_requested = True  # a request still pending when this one loads it
        session.commit()
    monkeypatch.setattr(routes_module, "_run_worker", lambda *_a: None)  # no scan in between
    real_check = routes_module._reject_conflict

    def check_while_the_worker_consumes(session: Session, path: Path) -> None:
        other = sqlite3.connect(tmp_path / "lock.db")
        other.execute("UPDATE library SET rescan_requested = 0 WHERE id = ?", (library["id"],))
        other.commit()
        other.close()
        real_check(session, path)

    monkeypatch.setattr(routes_module, "_reject_conflict", check_while_the_worker_consumes)
    folders = f"/api/libraries/{library['id']}/folders"
    assert client.post(folders, json={"path": str(disk_b)}).status_code == 201

    with factory() as session:
        row = session.get(Library, library["id"])
        assert row is not None and row.rescan_requested is True


def _cancel(factory: sessionmaker[Session], task_id: int) -> None:
    with factory() as session:
        task = session.get(Task, task_id)
        if task is not None:
            session.delete(task)
            session.commit()


def test_a_cancelled_metadata_run_saves_nothing(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    _one_episode(factory, tmp_path)
    with factory() as session:
        library_id = session.scalars(select(Library.id)).one()
    task_id = _task(factory, type=TaskType.METADATA, library_id=library_id)

    class CancelledMidFetch(_Provider):
        def fetch(self, parsed: ParsedFields) -> SeriesMetadata | None:
            _cancel(factory, task_id)  # cancelled from the Tasks view while fetching
            return SeriesMetadata(title="Show", external_id="9", provider="test")

    registry = MetadataRegistry(
        anime=CancelledMidFetch(), movie=CancelledMidFetch(), series=CancelledMidFetch()
    )
    normalize_module._process_task(factory, task_id, tmp_path / "data" / "normalized", registry)

    with factory() as session:
        assert session.scalars(select(Series)).one().external_id is None


def test_a_cancelled_thumbnail_run_saves_nothing(
    tmp_path: Path, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _one_episode(factory, tmp_path)
    with factory() as session:
        library_id = session.scalars(select(Library.id)).one()
    task_id = _task(factory, type=TaskType.THUMBNAIL, library_id=library_id)

    def extract(source: Path, out: Path) -> bool:
        _cancel(factory, task_id)  # cancelled while ffmpeg cut the image
        _touch(out, b"jpg")
        return True

    monkeypatch.setattr(normalize_module, "extract_thumbnail", extract)
    _run(factory, task_id, tmp_path)

    with factory() as session:
        assert session.scalars(select(Episode)).one().thumbnail_path is None


# --- review round 3 ---------------------------------------------------------------------


def _trashed_with_missing_copy(
    factory: sessionmaker[Session], tmp_path: Path
) -> tuple[int, Path, Path, Path]:
    """An episode whose original was trashed and whose mp4 is (for now) missing — so a
    scan plans to drop it — plus a second file that keeps the folder non-empty."""
    from movora.scanner import scan_library

    root = tmp_path / "lib"
    original = _touch(root / "Show" / "Show - 01.mkv")
    _touch(root / "Show" / "Show - 02.mkv")
    library_id = _library(factory, root)
    with factory() as session:
        library = session.get(Library, library_id)
        assert library is not None
        scan_library(session, library, title_prober=lambda _p: None)
        media = session.scalar(select(MediaFile).where(MediaFile.path == str(original)))
        assert media is not None
        mp4 = tmp_path / "data" / "normalized" / f"{media.id}.mp4"
        media.normalized_path = str(mp4)
        media.original_deleted = True
        session.commit()
        media_id = media.id
    original.unlink()  # in the trash; the mp4 is not there yet
    return library_id, root, mp4, Path(str(media_id))


def test_a_kept_record_keeps_its_mp4(tmp_path: Path, factory: sessionmaker[Session]) -> None:
    """The mp4 came back before the save: the record is kept — and its mp4 must not be
    deleted by the cleanup that the stale plan had queued for it."""
    from movora.scanner import scan_library

    library_id, root, mp4, _ = _trashed_with_missing_copy(factory, tmp_path)
    _touch(root / "Show" / "Show - 03.mkv")  # makes the scan read a title
    restored: list[bool] = []

    def title(_path: Path) -> str | None:
        if not restored:
            restored.append(True)
            _touch(mp4, b"mp4")  # the copy is back while titles are read
        return None

    with factory() as session:
        library = session.get(Library, library_id)
        assert library is not None
        scan_library(session, library, title_prober=title, data_dir=tmp_path / "data")
        kept = session.scalar(select(MediaFile).where(MediaFile.normalized_path == str(mp4)))
        assert kept is not None
    assert mp4.exists()


def test_a_file_back_while_the_save_waits_for_the_lock_keeps_its_entry(
    tmp_path: Path, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan was confirmed after the titles; then the save waited on another writer,
    and the missing file came back meanwhile. The save must not apply that stale plan."""
    from movora.db.models import WatchState

    root = tmp_path / "lib"
    returning = _touch(root / "Show" / "Show - 01.mkv")
    _touch(root / "Show" / "Show - 02.mkv")
    library_id = _library(factory, root)
    monkeypatch.setattr(scanner_module, "probe_container_title", lambda _p: None)
    _run(factory, _task(factory, type=TaskType.SCAN, library_id=library_id), tmp_path)
    with factory() as session:
        media = session.scalar(select(MediaFile).where(MediaFile.path == str(returning)))
        assert media is not None
        record_watch(session, current_user(session), media.episode_id, position_seconds=456.0)
        session.commit()

    aside = returning.rename(tmp_path / "aside.mkv")
    other = HeldLock(tmp_path / "lock.db")
    from movora.scanner import still_holds as real_holds

    calls: list[int] = []

    def holds_then_the_nas_returns(plan: Any) -> bool:
        answer = real_holds(plan)
        calls.append(1)
        if len(calls) == 1:  # the saver's first look: true — then the wait for the lock
            other.take()
            threading.Timer(0.3, lambda: aside.rename(returning)).start()
            other.release_after(1.0)
        return answer

    monkeypatch.setattr("movora.normalize.still_holds", holds_then_the_nas_returns)
    _run(factory, _task(factory, type=TaskType.SCAN, library_id=library_id), tmp_path)

    with factory() as session:
        media = session.scalar(select(MediaFile).where(MediaFile.path == str(returning)))
        assert media is not None
        state = session.scalar(select(WatchState).where(WatchState.episode_id == media.episode_id))
        assert state is not None and state.position_seconds == 456.0


def test_removing_a_folder_checks_files_outside_the_write_lock(
    tmp_path: Path,
    factory: sessionmaker[Session],
    probe: LockProbe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disk_a, disk_b = tmp_path / "a", tmp_path / "b"
    _touch(disk_a / "Alpha" / "Alpha - 01.mkv")
    original = _touch(disk_b / "Beta" / "Beta - 01.mkv")
    client = _client(tmp_path)
    library = client.post(
        "/api/libraries", json={"path": str(disk_a), "name": "A", "kind": "anime"}
    ).json()
    url = f"/api/libraries/{library['id']}/folders"
    folder_id = client.post(url, json={"path": str(disk_b)}).json()["extra_folders"][0]["id"]
    with factory() as session:
        media = session.scalar(select(MediaFile).where(MediaFile.path == str(original.resolve())))
        assert media is not None
        media.normalized_path = str(_touch(tmp_path / "data" / "normalized" / f"{media.id}.mp4"))
        media.original_deleted = True  # a local-only copy: the check reads the file
        session.commit()

    real_is_file = Path.is_file

    def is_file(self: Path) -> bool:
        if self.suffix == ".mp4":
            probe.check(f"is_file {self.name}")
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", is_file)
    response = client.delete(f"{url}/{folder_id}", params={"confirm_local_copies": "true"})
    assert response.status_code == 200
    assert probe.calls and probe.violations == []

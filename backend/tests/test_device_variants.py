"""Device-aware prefetch (plan §13.2). Variants are never rotated away."""

import json
from pathlib import Path

import pytest
from sqlalchemy import select

from movora import device_variants as device_variants_module
from movora.db.base import create_db_engine, create_session_factory, init_db
from movora.db.models import (
    Device,
    Episode,
    Library,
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
from movora.device_variants import ensure_device_variants, run_device_prefetch
from movora.domain import CapabilityProfile
from movora.normalize import PRIORITY_DEVICE_NOW, PRIORITY_WATCH_AHEAD

TV = CapabilityProfile(
    video_codecs=("av1", "h264", "hevc", "hevc-10", "mpeg4", "vp9"),
    audio_codecs=("aac", "ac3", "eac3", "flac", "mp3", "opus", "pcm", "vorbis"),
    containers=("avi", "mkv", "mp4", "webm"),
)
# A Hi10P source the TV can't Direct Play -> always needs a variant.
HI10P = {"video_codec": "h264", "video_pix_fmt": "yuv420p10le", "audio_codec": "aac",
         "audio_channels": 2}
# Hi10P video (neither profile plays 10-bit -> both transcode) + AC-3 5.1 audio, so the
# audio branch diverges by profile: one copies AC-3, the other falls back to stereo AAC.
HI10P_AC3 = {"video_codec": "h264", "video_pix_fmt": "yuv420p10le", "audio_codec": "ac3",
             "audio_channels": 6}
PROFILE_AC3 = CapabilityProfile(video_codecs=("h264",), audio_codecs=("aac", "ac3"),
                                containers=("mp4", "mkv"))
PROFILE_AAC = CapabilityProfile(video_codecs=("h264",), audio_codecs=("aac",),
                                containers=("mp4", "mkv"))


def _factory() -> object:
    engine = create_db_engine(":memory:")
    init_db(engine)
    return create_session_factory(engine)


def _build(session: object, tmp_path: Path, count: int) -> tuple[Device, Series, list[Episode]]:
    user = User(username="u", password_hash="", role=UserRole.ADMIN)
    device = Device(user=user, name="TV", token_hash="t")
    library = Library(path="/a", name="A", kind=LibraryKind.ANIME)
    series = Series(title="Show", library=library)
    season = Season(number=1, series=series)
    episodes: list[Episode] = []
    for number in range(1, count + 1):
        episode = Episode(number=number, season=season)
        media = tmp_path / f"ep{number}.mkv"
        media.write_bytes(b"x")
        MediaFile(episode=episode, path=str(media))
        episodes.append(episode)
    session.add_all([user, device, library, series, season, *episodes])  # type: ignore[attr-defined]
    session.commit()  # type: ignore[attr-defined]
    return device, series, episodes


def test_ensure_queues_current_and_ahead(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("movora.device_variants.probe_media", lambda _p: dict(HI10P))
    with _factory()() as session:  # type: ignore[operator]
        device, _series, eps = _build(session, tmp_path, 4)
        assert ensure_device_variants(session, TV, device.id, eps[0], ahead=2) is True
        tasks = list(
            session.scalars(
                select(Task).where(Task.type == TaskType.PREPARE_VARIANT).order_by(Task.id)
            )
        )
        assert len(tasks) == 3  # current + 2 ahead, not the 4th episode
        assert tasks[0].media_file_id == eps[0].media_files[0].id
        assert tasks[0].priority == PRIORITY_DEVICE_NOW  # current episode: top priority
        assert all(task.priority == PRIORITY_WATCH_AHEAD for task in tasks[1:])  # look-ahead
        assert all(task.recipe_id == "mp4-h264-aac@1" for task in tasks)
        # Idempotent: a second sweep with the same in-flight tasks queues nothing new.
        assert ensure_device_variants(session, TV, device.id, eps[0], ahead=2) is False


def test_distinct_profiles_get_separate_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two devices needing different formats for the same file get separate variants
    (keyed by recipe) — one device's variant never overwrites the other's. Two devices
    needing the same format share one variant (deduped)."""
    monkeypatch.setattr("movora.device_variants.probe_media", lambda _p: dict(HI10P_AC3))
    with _factory()() as session:  # type: ignore[operator]
        device_a, _series, eps = _build(session, tmp_path, 1)
        device_b = Device(user=device_a.user, name="Phone", token_hash="t2")
        session.add(device_b)
        session.commit()
        ep = eps[0]
        # AC-3-capable device copies AC-3; AAC-only device transcodes to stereo AAC.
        assert ensure_device_variants(session, PROFILE_AC3, device_a.id, ep, ahead=0) is True
        assert ensure_device_variants(session, PROFILE_AAC, device_b.id, ep, ahead=0) is True
        tasks = list(
            session.scalars(select(Task).where(Task.type == TaskType.PREPARE_VARIANT))
        )
        assert len(tasks) == 2  # one per format
        assert len({task.recipe_id for task in tasks}) == 2  # distinct recipes, no overwrite
        # Re-running the same profile shares the in-flight variant — nothing new queued.
        assert ensure_device_variants(session, PROFILE_AC3, device_a.id, ep, ahead=0) is False
        assert len(list(session.scalars(select(Task.id)))) == 2


def test_prefetch_keeps_every_existing_variant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Playing an episode prepares the next ones and deletes nothing: the variants of the
    episodes far behind and far ahead stay, files and rows (the old rotation is gone)."""
    monkeypatch.setattr(device_variants_module, "start_workers", lambda *_args: None)
    factory = _factory()
    with factory() as session:  # type: ignore[operator]
        device, _series, eps = _build(session, tmp_path, 5)
        device.capabilities = json.dumps(
            {"video_codecs": list(TV.video_codecs), "audio_codecs": list(TV.audio_codecs)}
        )
        for episode in eps:
            path = tmp_path / f"v{episode.number}.mp4"
            path.write_bytes(b"v")
            session.add(
                MediaVariant(
                    media_file_id=episode.media_files[0].id, recipe_id="mp4-h264-aac@1",
                    path=str(path), status=VariantStatus.READY, quality_score=80,
                    video_codec="h264", audio_codec="aac", container="mp4",
                )
            )
        session.commit()
        device_id, current = device.id, eps[2].id

    run_device_prefetch(factory, tmp_path / "data" / "normalized", None, device_id, current)  # type: ignore[arg-type]

    for number in range(1, 6):
        assert (tmp_path / f"v{number}.mp4").exists()
    with factory() as session:  # type: ignore[operator]
        assert len(list(session.scalars(select(MediaVariant)))) == 5

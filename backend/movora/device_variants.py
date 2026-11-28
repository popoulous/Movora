"""Device-aware prefetch + retention (IMPLEMENTATION_PLAN §13.2).

When a device plays an episode we make sure a playable variant exists for the current
episode and the next few (prefetch), and — if rotation is enabled — delete the device
variants that fell outside a sliding window around what's being watched. The original
files and the v1 web variant are never touched; only surgical device variants rotate.

This runs in the background (off the playback request), one transcode at a time on the
heavy worker, with the current episode at top priority so it's ready first.
"""

from __future__ import annotations

import contextlib
import json
import threading
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from movora import settings_store
from movora.compat import (
    SourceStreams,
    parse_capabilities,
    save_source_streams,
    select_source,
    source_streams,
)
from movora.db.models import Device, Episode, JobStatus, MediaFile, Series, Task, TaskType
from movora.device_planner import variant_target
from movora.domain import CapabilityProfile
from movora.ffprobe import probe_media
from movora.metadata import MetadataRegistry
from movora.normalize import (
    PRIORITY_DEVICE_NOW,
    PRIORITY_WATCH_AHEAD,
    enqueue_normalize,
    enqueue_prepare_variant,
    enqueue_subtitle,
    should_normalize,
    start_workers,
)
from movora.recipes import DEFAULT_RECIPE, recipe_id_for

# episode_playback schedules these two entry points as a BackgroundTask on every poll.
# Without a lock, concurrent polls each run the "is a task already active?" check in their
# own session before the others commit, so duplicate NORMALIZE/PREPARE_VARIANT tasks slip
# through (e.g. 3 tasks for one prefetch target). Serializing the decide-enqueue-commit
# section makes each scheduler see the previous one's committed tasks, so the dedup holds.
_ENQUEUE_LOCK = threading.Lock()


def _ordered_episodes(series: Series) -> list[Episode]:
    episodes: list[Episode] = []
    for season in sorted(series.seasons, key=lambda s: s.number):
        episodes.extend(sorted(season.episodes, key=lambda episode: episode.number))
    return episodes


def _index_of(episodes: list[Episode], episode_id: int) -> int | None:
    for index, episode in enumerate(episodes):
        if episode.id == episode_id:
            return index
    return None


def _warm_lookahead_subtitles(
    session: Session, series: Series, current: Episode, ahead: int, data_dir: Path
) -> bool:
    """Pre-extract embedded subtitles for the next ``ahead`` episodes (the one playing now is
    extracted on demand by the player) at look-ahead priority. Returns True if anything queued."""
    ordered = _ordered_episodes(series)
    index = _index_of(ordered, current.id)
    if index is None:
        return False
    queued = False
    for candidate in ordered[index + 1 : index + ahead + 1]:
        if candidate.media_files and enqueue_subtitle(
            session, candidate.media_files[0].id, data_dir, PRIORITY_WATCH_AHEAD
        ):
            queued = True
    return queued


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _ensure_one(
    session: Session,
    profile: CapabilityProfile,
    device_id: int,
    media_file: MediaFile,
    priority: int,
) -> bool:
    """Queue a prepare for this file if the device can't play it and has no ready variant."""
    path = Path(media_file.path)
    if not path.is_file():
        return False
    probe = probe_media(path) or {}  # before any write of this file: slow on a NAS
    container = path.suffix.lstrip(".").lower() or None
    if media_file.video_codec is None and media_file.audio_codec is None:
        src = SourceStreams(
            _str(probe.get("video_codec")), _str(probe.get("video_pix_fmt")),
            _str(probe.get("audio_codec")), container,
        )
        save_source_streams(session, media_file, src)
    else:
        src = SourceStreams(
            media_file.video_codec, media_file.video_pix_fmt,
            media_file.audio_codec, media_file.container or container,
        )
    if not select_source(profile, list(media_file.variants), media_file, src).needs_variant:
        return False
    target = variant_target(probe, profile)
    recipe_id = recipe_id_for(target.container, target.video_codec, target.audio_codec)
    return enqueue_prepare_variant(session, media_file.id, device_id, recipe_id, priority)


def ensure_device_variants(
    session: Session, profile: CapabilityProfile, device_id: int, episode: Episode, ahead: int
) -> bool:
    """Queue prepares for the current + next ``ahead`` episodes that need a device variant.

    The current episode runs at top priority (you're watching it now); the look-ahead is
    background prefetch. Returns True if anything was queued.
    """
    ordered = _ordered_episodes(episode.season.series)
    index = _index_of(ordered, episode.id)
    if index is None:
        return False
    queued = False
    for offset, candidate in enumerate(ordered[index : index + ahead + 1]):
        if not candidate.media_files:
            continue
        priority = PRIORITY_DEVICE_NOW if offset == 0 else PRIORITY_WATCH_AHEAD
        if _ensure_one(session, profile, device_id, candidate.media_files[0], priority):
            queued = True
        # Commit per episode: the next one starts with a probe on the NAS, which must not
        # run while this one's queued task holds the write lock.
        session.commit()
    return queued


def enforce_retention(
    session: Session, series: Series, current_episode: Episode, ahead: int, behind: int
) -> int:
    """Delete device variants outside the window [current-behind, current+ahead].

    Keeps the episode being watched and a sliding window around it; never deletes the
    original file or the v1 web variant. Returns how many variants were removed.
    """
    ordered = _ordered_episodes(series)
    index = _index_of(ordered, current_episode.id)
    if index is None:
        return 0
    keep = {ep.id for ep in ordered[max(0, index - behind) : index + ahead + 1]}
    # Rows first, files after the commit: deleting files on the NAS while the write lock is
    # held would make every other writer wait on the disk.
    files: list[Path] = []
    removed = 0
    for episode in ordered:
        if episode.id in keep:
            continue
        for media_file in episode.media_files:
            for variant in list(media_file.variants):
                if variant.recipe_id == DEFAULT_RECIPE.id:
                    continue  # the web Direct-Play variant is not a rotating device variant
                if variant.path:
                    files.append(Path(variant.path))
                session.delete(variant)
                removed += 1
    session.commit()
    for path in files:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
    return removed


def run_device_prefetch(
    session_factory: sessionmaker[Session],
    output_dir: Path,
    registry: MetadataRegistry,
    device_id: int,
    episode_id: int,
) -> None:
    """Background entry point: build the current episode's variant on demand + prefetch the
    next few, then rotate (if enabled). Gated by the optimize-on-play setting."""
    queued = False
    with _ENQUEUE_LOCK, session_factory() as session:
        if not settings_store.get_bool(session, settings_store.DEVICE_PREFETCH):
            return  # optimization on playback is off
        device = session.get(Device, device_id)
        episode = session.get(Episode, episode_id)
        if device is None or episode is None or not device.capabilities:
            return
        profile = parse_capabilities(json.loads(device.capabilities))
        if profile is None:
            return
        ahead = settings_store.get_int(session, settings_store.PREPARE_AHEAD_COUNT)
        behind = settings_store.get_int(session, settings_store.RETAIN_BEHIND_COUNT)
        queued = ensure_device_variants(session, profile, device.id, episode, ahead)
        if _warm_lookahead_subtitles(
            session, episode.season.series, episode, ahead, output_dir.parent
        ):
            queued = True
        if settings_store.get_bool(session, settings_store.DEVICE_RETENTION):
            enforce_retention(session, episode.season.series, episode, ahead, behind)
    if queued:
        start_workers(session_factory, output_dir, registry)


def populate_series_codecs(session_factory: sessionmaker[Session], series_id: int) -> None:
    """Probe + persist source codecs for a series' un-probed media files (so the series
    view's per-episode device-ready badges are accurate). Cheap, one-time per file."""
    with session_factory() as session:
        series = session.get(Series, series_id)
        if series is None:
            return
        for season in series.seasons:
            for episode in season.episodes:
                for media_file in episode.media_files:
                    if media_file.video_codec is None and media_file.audio_codec is None:
                        source_streams(session, media_file)  # probes + persists


def populate_all_codecs(session_factory: sessionmaker[Session]) -> None:
    """Probe + persist source codecs for every un-probed media file, so the device
    optimization overview is accurate. One-time per file; cheap ffprobe, in the background."""
    with session_factory() as session:
        ids = list(
            session.scalars(
                select(MediaFile.id).where(
                    MediaFile.video_codec.is_(None), MediaFile.audio_codec.is_(None)
                )
            )
        )
        for media_file_id in ids:
            media_file = session.get(MediaFile, media_file_id)
            if media_file is not None:
                source_streams(session, media_file)  # probes + persists


def _has_active_normalize(session: Session, media_file_id: int) -> bool:
    return (
        session.scalar(
            select(Task.id)
            .where(
                Task.type == TaskType.NORMALIZE,
                Task.media_file_id == media_file_id,
                Task.status.in_((JobStatus.PENDING, JobStatus.RUNNING)),
            )
            .limit(1)
        )
        is not None
    )


def prepare_browser_normalize(
    session_factory: sessionmaker[Session],
    output_dir: Path,
    registry: MetadataRegistry,
    episode_id: int,
) -> None:
    """Background entry point: web-normalize the episode the browser is playing + prefetch
    the next few. The browser's "device variant" is the v1 web mp4, so this is a NORMALIZE —
    the current episode at top priority (you're waiting), the look-ahead as prefetch.
    """
    queued = False
    with _ENQUEUE_LOCK, session_factory() as session:
        episode = session.get(Episode, episode_id)
        if episode is None:
            return
        ahead = settings_store.get_int(session, settings_store.PREPARE_AHEAD_COUNT)
        ordered = _ordered_episodes(episode.season.series)
        index = _index_of(ordered, episode.id)
        if index is None:
            return
        for offset, candidate in enumerate(ordered[index : index + ahead + 1]):
            if not candidate.media_files:
                continue
            media_file = candidate.media_files[0]
            # Skip the (expensive) probe if it's already queued/running for this file.
            if _has_active_normalize(session, media_file.id) or not should_normalize(media_file):
                continue
            priority = PRIORITY_DEVICE_NOW if offset == 0 else PRIORITY_WATCH_AHEAD
            if enqueue_normalize(session, [media_file.id], priority=priority) > 0:
                queued = True
        if _warm_lookahead_subtitles(
            session, episode.season.series, episode, ahead, output_dir.parent
        ):
            queued = True
    if queued:
        start_workers(session_factory, output_dir, registry)

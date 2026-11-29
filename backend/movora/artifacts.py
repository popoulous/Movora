"""Generated-file cleanup for a media file.

A media file produces several derived files: the v1 web-normalized mp4, device variants,
the thumbnail, and a preserved-assets dir (subtitles/fonts kept when the original is
deleted). When the source disappears — a library delete, or a scan that finds the file
gone from disk — all of these must go too, or they linger as garbage (the owner saw
normalized episodes left behind after a series was removed).
"""

from __future__ import annotations

import contextlib
import shutil
from pathlib import Path

from movora.db.models import MediaFile


def media_file_artifact_paths(media_file: MediaFile, data_dir: Path) -> list[Path]:
    """Every generated file for this media file (call while the row is still attached)."""
    normalized = data_dir / "normalized"
    paths = [
        normalized / f"{media_file.id}.mp4",
        normalized / f"{media_file.id}.part.mp4",
        data_dir / "thumbnails" / f"{media_file.id}.jpg",
    ]
    if media_file.normalized_path:
        paths.append(Path(media_file.normalized_path))
    paths.extend(Path(v.path) for v in media_file.variants if v.path)  # device variants
    # The episode's thumbnail is NOT listed here: it is shared by every file of the episode
    # (it's named after whichever file produced it, ``thumbnails/<id>.jpg`` above), so
    # removing one duplicate must not take the image the remaining file still shows.
    return paths


def release_episode_thumbnail(media_file: MediaFile) -> None:
    """Before ``media_file`` goes: if its episode's thumbnail was made from this file,
    unlink the reference so the thumbnail task regenerates it from a remaining file (the
    image itself is this file's own ``<id>.jpg``, deleted with its other artifacts)."""
    episode = media_file.episode
    if (
        episode is not None
        and episode.thumbnail_path
        and Path(episode.thumbnail_path).name == f"{media_file.id}.jpg"
    ):
        episode.thumbnail_path = None


CopyState = tuple[bool, str | None, tuple[str, ...]]


def copy_state(media_file: MediaFile) -> CopyState:
    """What the database says about a file's copies — trashed original or not, the
    normalized path, the variants' paths — read without touching the filesystem. Taken
    while deciding (outside any lock) and compared again under the write lock: if it
    changed in between, the decision is no longer safe."""
    return (
        media_file.original_deleted,
        media_file.normalized_path,
        tuple(sorted(variant.path for variant in media_file.variants if variant.path)),
    )


def copies_on_disk(state: CopyState) -> bool:
    """``has_local_copy`` for a snapshot: the original was trashed and one of Movora's
    own copies is on disk. Filesystem only — run it outside any write transaction."""
    original_deleted, normalized, variants = state
    if not original_deleted:
        return False
    return any(Path(path).is_file() for path in (normalized, *variants) if path)


def has_local_copy(media_file: MediaFile) -> bool:
    """True when the original was sent to the trash (``delete_original``) and Movora's own
    playable copy is the only one left — such a record must never be pruned as missing."""
    if not media_file.original_deleted:
        return False
    if media_file.normalized_path and Path(media_file.normalized_path).is_file():
        return True
    return any(variant.path and Path(variant.path).is_file() for variant in media_file.variants)


def assets_dir(media_file_id: int, data_dir: Path) -> Path:
    return data_dir / "assets" / str(media_file_id)


def unlink_paths(paths: list[Path]) -> None:
    for path in paths:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def remove_media_file_artifacts(media_file: MediaFile, data_dir: Path) -> None:
    """Delete every generated file for a media file (row still attached)."""
    release_episode_thumbnail(media_file)
    unlink_paths(media_file_artifact_paths(media_file, data_dir))
    with contextlib.suppress(OSError):
        shutil.rmtree(assets_dir(media_file.id, data_dir), ignore_errors=True)

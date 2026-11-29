"""Movora's own files: what it may write and delete, and the cleanup of a media file.

A media file produces several derived files: the v1 web-normalized mp4, device variants,
the thumbnail, and an assets dir (cached subtitles and fonts). When the source disappears
— a library delete, a folder taken out, or a scan that finds the file gone from disk —
all of these must go too, or they linger as garbage.

The one rule above all: an original is never touched. Movora writes, replaces and deletes
only files it owns — under its data directory and under no library folder (``owned``).
Every write and delete of a generated file goes through that check, so even a library
folder that overlaps the data directory can't have an original overwritten or removed.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
from collections.abc import Iterable
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from movora.db.models import Library, LibraryFolder, MediaFile

log = logging.getLogger(__name__)


class NotOwnedError(PermissionError):
    """A write or delete aimed at a file Movora doesn't own (an original, or anything
    outside its data directory). An OSError, so best-effort cache writes skip it quietly
    while a transcode fails with this message."""


_guard_lock = threading.Lock()
_data_dirs: set[Path] = set()
_media_roots: set[Path] = set()


def _key(path: Path | str) -> Path:
    return Path(os.path.normcase(Path(path).resolve()))


def _within(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def own_data_dir(data_dir: Path) -> None:
    """Movora's data directory: only what lies below it can be Movora's."""
    with _guard_lock:
        _data_dirs.add(_key(data_dir))


def remember_media_roots(paths: Iterable[Path | str]) -> None:
    """Library folders: nothing under one is ever Movora's. Only ever added to — a folder
    taken out still holds originals, and a stale entry can only make the check stricter."""
    keys = {_key(path) for path in paths}
    with _guard_lock:
        _media_roots.update(keys)


def load_media_roots(session: Session) -> None:
    """Every library folder in the database (cheap: two small selects)."""
    remember_media_roots(
        [*session.scalars(select(Library.path)), *session.scalars(select(LibraryFolder.path))]
    )


def reset_guard() -> None:
    """Forget the registered directories (tests)."""
    with _guard_lock:
        _data_dirs.clear()
        _media_roots.clear()


def overlaps_data_dir(folder: Path | str) -> bool:
    """Does a library folder overlap a data directory (either inside the other)?"""
    key = _key(folder)
    with _guard_lock:
        dirs = set(_data_dirs)
    return any(_within(key, data) or _within(data, key) for data in dirs)


def owned(path: Path | str) -> bool:
    """May Movora write or delete this file? Strictly below a registered data directory
    (when one is registered) and under no library folder."""
    key = _key(path)
    with _guard_lock:
        dirs, roots = set(_data_dirs), set(_media_roots)
    if dirs and not any(key != data and key.is_relative_to(data) for data in dirs):
        return False
    return not any(_within(key, root) for root in roots)


def require_owned(*paths: Path | str) -> None:
    """Raise NotOwnedError unless Movora owns every one of ``paths``."""
    for path in paths:
        if not owned(path):
            raise NotOwnedError(f"refusing to write outside Movora's own files: {path}")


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


def assets_dir(media_file_id: int, data_dir: Path) -> Path:
    return data_dir / "assets" / str(media_file_id)


def unlink_paths(paths: list[Path]) -> None:
    """Delete generated files; anything Movora doesn't own is left alone and logged."""
    for path in paths:
        if not owned(path):
            log.warning("not deleting %s: not one of Movora's own files", path)
            continue
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def _holds_media_root(directory: Path) -> bool:
    key = _key(directory)
    with _guard_lock:
        roots = set(_media_roots)
    return any(_within(root, key) for root in roots)


def remove_tree(directory: Path) -> None:
    """Delete a generated directory (an assets dir), only if Movora owns it and no
    library folder lies inside it. Never a blind recursive delete: walked bottom-up
    without following links, each file checked on its own, a directory removed only
    once it is empty — so an original somewhere inside is left alone."""
    if not owned(directory) or _holds_media_root(directory):
        log.warning("not deleting %s: not one of Movora's own directories", directory)
        return
    for current, dirs, files in os.walk(directory, topdown=False, followlinks=False):
        base = Path(current)
        for name in files:
            path = base / name
            if owned(path):
                with contextlib.suppress(OSError):
                    path.unlink()
            else:
                log.warning("not deleting %s: not one of Movora's own files", path)
        for name in dirs:
            sub = base / name
            if sub.is_symlink():
                if owned(sub):  # the link itself; its target is never followed
                    with contextlib.suppress(OSError):
                        sub.unlink()
                continue
            with contextlib.suppress(OSError):
                sub.rmdir()  # only succeeds once empty
    with contextlib.suppress(OSError):
        directory.rmdir()


def remove_media_file_artifacts(media_file: MediaFile, data_dir: Path) -> None:
    """Delete every generated file for a media file (row still attached)."""
    release_episode_thumbnail(media_file)
    unlink_paths(media_file_artifact_paths(media_file, data_dir))
    remove_tree(assets_dir(media_file.id, data_dir))

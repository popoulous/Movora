"""A library made of several folders (e.g. the same kind of content on two disks).

Each folder is judged on its own: one that can't be reached keeps its entries — and its
watch history — untouched, while the reachable ones scan as usual. These also pin down the
scanner fixes that the multi-folder layout made pressing: renumbering seasons without
losing anyone's progress, a shared season numbering across release folders, and never
pruning on a partial or mismatched view of a share.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from movora import normalize as normalize_module
from movora import scanner as scanner_module
from movora import storage as storage_module
from movora.api.app import create_app
from movora.config import Settings
from movora.db.base import create_db_engine, create_session_factory, init_db
from movora.db.models import (
    Episode,
    JobStatus,
    Library,
    LibraryFolder,
    LibraryKind,
    MediaFile,
    Task,
    TaskType,
    WatchState,
)
from movora.metadata import MetadataRegistry
from movora.scanner import MISSING_GRACE, scan_library
from movora.storage import (
    RequiredMount,
    parse_mountinfo,
    parse_required_mounts,
    root_available,
)
from movora.watch import current_user, record_watch

# --- helpers -----------------------------------------------------------------


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return path


def _session() -> Session:
    engine = create_db_engine(":memory:")
    init_db(engine)
    return create_session_factory(engine)()


def _library(session: Session, *roots: Path, kind: LibraryKind = LibraryKind.ANIME) -> Library:
    library = Library(path=str(roots[0]), name="Anime", kind=kind)
    session.add(library)
    session.flush()
    for root in roots[1:]:
        session.add(LibraryFolder(library_id=library.id, path=str(root)))
    session.commit()
    return library


def _scan(session: Session, library: Library, data_dir: Path | None = None) -> list[int]:
    return scan_library(session, library, title_prober=lambda _p: None, data_dir=data_dir)


Clock = Callable[[timedelta], None]


def _scan_past_grace(
    session: Session, library: Library, clock: Clock, data_dir: Path | None = None
) -> None:
    """A file gone for good: seen missing by one scan, still missing a grace later."""
    _scan(session, library, data_dir)
    clock(MISSING_GRACE)
    _scan(session, library, data_dir)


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


def _require_mounts(
    monkeypatch: pytest.MonkeyPatch, mounts: list[RequiredMount], reader: Callable[[], str]
) -> None:
    monkeypatch.setattr(storage_module, "_required", tuple(mounts))
    monkeypatch.setattr(storage_module, "_read_mount_table", reader)


def _mountinfo(point: Path, fstype: str, mount_id: int = 40) -> str:
    return (
        "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"
        f"{mount_id} 1 0:50 / {point.as_posix()} rw - {fstype} //nas/media rw\n"
    )


# --- scanning across folders -------------------------------------------------


def test_one_show_split_over_two_disks_is_one_series(tmp_path: Path) -> None:
    disk_a, disk_b = tmp_path / "a", tmp_path / "b"
    first = _touch(disk_a / "Show" / "Season 1" / "Show - 01.mkv")
    second = _touch(disk_b / "Show" / "Season 2" / "Show - 01.mkv")
    with _session() as session:
        library = _library(session, disk_a, disk_b)
        assert len(_scan(session, library)) == 2

        assert _slot(session, first) == ("Show", 1, 1)
        assert _slot(session, second) == ("Show", 2, 1)


def test_release_folders_of_one_show_share_a_season_numbering(tmp_path: Path) -> None:
    disk_a, disk_b = tmp_path / "a", tmp_path / "b"
    alpha = _touch(disk_a / "Show [Release A]" / "Arc Alpha" / "Show - 01.mkv")
    beta = _touch(disk_b / "Show [Release B]" / "Arc Beta" / "Show - 01.mkv")
    with _session() as session:
        library = _library(session, disk_a, disk_b)
        _scan(session, library)

        assert _slot(session, alpha) == ("Show", 1, 1)
        assert _slot(session, beta) == ("Show", 2, 1)  # not a second file on S1E1


def test_an_unmarked_folder_skips_a_season_an_explicit_folder_holds(tmp_path: Path) -> None:
    disk_a, disk_b = tmp_path / "a", tmp_path / "b"
    marked = _touch(disk_a / "Show" / "Season 1" / "Show - 01.mkv")
    unmarked = _touch(disk_b / "Show" / "Arc Alpha" / "Show - 01.mkv")
    with _session() as session:
        library = _library(session, disk_a, disk_b)
        _scan(session, library)

        assert _slot(session, marked) == ("Show", 1, 1)
        assert _slot(session, unmarked) == ("Show", 2, 1)


def test_an_unreachable_folder_keeps_its_entries(tmp_path: Path, advance_clock: Clock) -> None:
    disk_a, disk_b = tmp_path / "a", tmp_path / "b"
    deleted = _touch(disk_a / "Kept" / "Kept - 01.mkv")
    _touch(disk_a / "Kept" / "Kept - 02.mkv")
    offline = _touch(disk_b / "Other" / "Other - 01.mkv")
    with _session() as session:
        library = _library(session, disk_a, disk_b)
        _scan(session, library)
        _watch(session, offline, 300.0)

        disk_b.rename(tmp_path / "b-unplugged")  # the second disk drops out
        deleted.unlink()  # ...while a file is really deleted from the first
        _scan_past_grace(session, library, advance_clock)

        assert _media(session, deleted) is None
        assert _media(session, offline) is not None
        assert _progress(session, offline) == 300.0


def test_a_disk_dropping_out_and_back_loses_no_progress(tmp_path: Path) -> None:
    """The full cycle: both disks up, each episode with its own progress; one disk drops
    out, a season folder that sorts first arrives meanwhile, the disk comes back."""
    disk_a, disk_b = tmp_path / "a", tmp_path / "b"
    b_files = _touch(disk_a / "Show" / "02 Arc B" / "Show - 01.mkv")
    c_files = _touch(disk_b / "Show" / "03 Arc C" / "Show - 01.mkv")
    with _session() as session:
        library = _library(session, disk_a, disk_b)
        _scan(session, library)
        assert _slot(session, b_files) == ("Show", 1, 1)
        assert _slot(session, c_files) == ("Show", 2, 1)
        _watch(session, b_files, 111.0)
        _watch(session, c_files, 222.0)

        disk_b.rename(tmp_path / "b-unplugged")
        _scan(session, library)
        # Frozen while half its folders are missing: nothing moved, nothing merged.
        assert _slot(session, b_files) == ("Show", 1, 1)
        assert _slot(session, c_files) == ("Show", 2, 1)

        a_files = _touch(disk_a / "Show" / "01 Arc A" / "Show - 01.mkv")
        _scan(session, library)
        assert _media(session, a_files) is None  # waits for the whole show to be visible

        (tmp_path / "b-unplugged").rename(disk_b)
        _scan(session, library)

        assert _slot(session, a_files) == ("Show", 1, 1)
        assert _slot(session, b_files) == ("Show", 2, 1)
        assert _slot(session, c_files) == ("Show", 3, 1)
        assert _progress(session, a_files) is None
        assert _progress(session, b_files) == 111.0
        assert _progress(session, c_files) == 222.0


def test_a_season_shift_on_one_disk_keeps_every_episodes_progress(tmp_path: Path) -> None:
    """Regression: a new first season used to shift the others file by file, landing a file
    on the episode still sitting at its target slot and merging the two progresses."""
    root = tmp_path / "lib"
    second = _touch(root / "Show" / "02 Arc B" / "Show - 01.mkv")
    third = _touch(root / "Show" / "03 Arc C" / "Show - 01.mkv")
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        _watch(session, second, 50.0)
        _watch(session, third, 900.0)

        first = _touch(root / "Show" / "01 Arc A" / "Show - 01.mkv")
        _scan(session, library)

        assert _slot(session, first) == ("Show", 1, 1)
        assert _slot(session, second) == ("Show", 2, 1)
        assert _slot(session, third) == ("Show", 3, 1)
        assert _progress(session, second) == 50.0
        assert _progress(session, third) == 900.0


def test_deleting_an_earlier_season_keeps_each_later_seasons_own_progress(
    tmp_path: Path, advance_clock: Clock
) -> None:
    """The deleted season's emptied episode must not hold its slot against the season
    moving up into it — that fell back to file moves and handed over its progress."""
    root = tmp_path / "lib"
    first = _touch(root / "Show" / "01 Arc A" / "Show - 01.mkv")
    second = _touch(root / "Show" / "02 Arc B" / "Show - 01.mkv")
    third = _touch(root / "Show" / "03 Arc C" / "Show - 01.mkv")
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        _watch(session, first, 300.0)
        _watch(session, second, 120.0)
        _watch(session, third, 60.0)

        first.unlink()
        first.parent.rmdir()
        _scan_past_grace(session, library, advance_clock)

        assert _slot(session, second) == ("Show", 1, 1)
        assert _slot(session, third) == ("Show", 2, 1)
        assert _progress(session, second) == 120.0
        assert _progress(session, third) == 60.0
        deleted_progress = select(WatchState).where(WatchState.position_seconds == 300.0)
        assert session.scalar(deleted_progress) is None


def test_a_renamed_file_keeps_its_episodes_progress(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    old_name = _touch(root / "Show" / "Show - 01.mkv")
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        _watch(session, old_name, 456.0)

        new_name = old_name.with_name("Show - 01 v2.mkv")
        old_name.rename(new_name)
        _scan(session, library)

        assert _media(session, old_name) is None
        assert _progress(session, new_name) == 456.0


def _shift_with_rename(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    """Two seasons, then a season that sorts first arrives while the old first season's
    file is renamed."""
    root = tmp_path / "lib"
    renamed_from = _touch(root / "Show" / "02 Arc B" / "Show - 01.mkv")
    third = _touch(root / "Show" / "03 Arc C" / "Show - 01.mkv")
    return root, renamed_from, renamed_from.with_name("Show - 01 v2.mkv"), third, (
        root / "Show" / "01 Arc A" / "Show - 01.mkv"
    )


def test_a_rename_during_a_season_shift_keeps_its_own_progress(tmp_path: Path) -> None:
    root, renamed_from, renamed_to, third, inserted = _shift_with_rename(tmp_path)
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        _watch(session, renamed_from, 456.0)
        _watch(session, third, 90.0)

        renamed_from.rename(renamed_to)
        _touch(inserted)
        _scan(session, library)

        assert _slot(session, inserted) == ("Show", 1, 1)
        assert _slot(session, renamed_to) == ("Show", 2, 1)
        assert _slot(session, third) == ("Show", 3, 1)
        assert _progress(session, renamed_to) == 456.0
        assert _progress(session, third) == 90.0
        assert _progress(session, inserted) is None  # the new season starts clean


def test_an_interrupted_scan_leaves_everything_where_it_was(tmp_path: Path) -> None:
    """All the slow reading happens before anything is written, and the whole change is
    one commit: a failure half-way leaves the index exactly as it was."""
    root, renamed_from, renamed_to, third, inserted = _shift_with_rename(tmp_path)
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        _watch(session, renamed_from, 456.0)
        old_id = cast(MediaFile, _media(session, renamed_from)).id

        renamed_from.rename(renamed_to)
        _touch(inserted)

        def failing_prober(path: Path) -> str | None:
            raise OSError("the NAS stopped answering")

        with pytest.raises(OSError):
            scan_library(session, library, title_prober=failing_prober)
        session.rollback()

        assert _slot(session, renamed_from) == ("Show", 1, 1)
        assert _slot(session, third) == ("Show", 2, 1)
        assert _progress(session, renamed_from) == 456.0
        assert _media(session, inserted) is None

        _scan(session, library)  # the next, clean run
        renamed = _media(session, renamed_to)
        assert renamed is not None and renamed.id == old_id  # the same record, renamed
        assert _slot(session, renamed_to) == ("Show", 2, 1)
        assert _progress(session, renamed_to) == 456.0
        assert _progress(session, inserted) is None


def test_only_an_unambiguous_rename_inherits(tmp_path: Path) -> None:
    """Same parsed numbers are not enough: the show has to match too, and exactly one
    file may have gone and one arrived for it. (A file that arrives on the episode a
    missing file still holds joins that episode and sees its progress — the progress
    belongs to the episode — but only a real rename carries the record itself.)"""
    root = tmp_path / "lib"
    flat = _touch(root / "Show - 01.mkv")  # flat: the show title comes from the file name
    boxed = _touch(root / "Box" / "Box - 01.mkv")
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        _watch(session, flat, 456.0)
        _watch(session, boxed, 33.0)
        boxed_id = cast(MediaFile, _media(session, boxed)).id

        flat_new = flat.with_name("Show - 01 v2.mkv")
        flat.rename(flat_new)
        other_show = _touch(root / "Another Show - 01.mkv")  # same numbers, other show
        # Inside one show's folder, two arrivals for one departure are ambiguous.
        boxed.rename(boxed.with_name("Box - 01 v2.mkv"))
        _touch(boxed.with_name("Box - 01 alt.mkv"))
        _scan(session, library)

        assert _progress(session, flat_new) == 456.0
        assert _progress(session, other_show) is None
        for arrival in ("Box - 01 alt.mkv", "Box - 01 v2.mkv"):
            media = _media(session, boxed.with_name(arrival))
            assert media is not None and media.id != boxed_id  # no record inherited


def test_a_half_finished_trash_is_set_right_by_the_next_scan(tmp_path: Path) -> None:
    """The trash step failed after its intent was saved: the original is still on disk,
    so it must count as present again (playback takes subtitles and fonts from it)."""
    root = tmp_path / "lib"
    original = _touch(root / "Show" / "Show - 01.mkv")
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        media = _media(session, original)
        assert media is not None
        media.original_deleted = True
        session.commit()

        _scan(session, library)

        restored = _media(session, original)
        assert restored is not None and restored.original_deleted is False


def test_a_mount_change_during_the_walk_renumbers_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listing taken across a remount is not trusted for placing files either: the show
    with files there is frozen, even where its other folders sit on a healthy disk."""
    share = tmp_path / "share"
    nas_root, local_root = share / "animek", tmp_path / "local"
    a_files = _touch(nas_root / "Show" / "01 Arc A" / "Show - 01.mkv")
    b_files = _touch(local_root / "Show" / "02 Arc B" / "Show - 01.mkv")
    reads = {"count": 0, "stable": True}

    def reader() -> str:
        reads["count"] += 1
        mount_id = 40 if reads["stable"] else 40 + reads["count"]
        return _mountinfo(share, "cifs", mount_id=mount_id)

    _require_mounts(monkeypatch, [RequiredMount(share, "cifs")], reader)
    with _session() as session:
        library = _library(session, nas_root, local_root)
        _scan(session, library)
        assert _slot(session, b_files) == ("Show", 2, 1)
        _watch(session, b_files, 77.0)

        reads["stable"] = False  # remounted while it is walked
        early = _touch(local_root / "Show" / "00 Arc Z" / "Show - 01.mkv")
        _scan(session, library)

        assert _slot(session, a_files) == ("Show", 1, 1)
        assert _slot(session, b_files) == ("Show", 2, 1)
        assert _media(session, early) is None
        assert _progress(session, b_files) == 77.0


def _scripted_mounts(monkeypatch: pytest.MonkeyPatch, share: Path) -> list[int]:
    """Mount ids handed out one per mount-table read; the last one repeats."""
    ids = [40]

    def reader() -> str:
        mount_id = ids.pop(0) if len(ids) > 1 else ids[0]
        return _mountinfo(share, "cifs", mount_id=mount_id)

    _require_mounts(monkeypatch, [RequiredMount(share, "cifs")], reader)
    return ids


def _split_show(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    share = tmp_path / "share"
    nas_root, local_root = share / "animek", tmp_path / "local"
    first = _touch(nas_root / "Show" / "01 Arc A" / "Show - 01.mkv")
    second = _touch(local_root / "Show" / "02 Arc B" / "Show - 01.mkv")
    return share, nas_root, local_root, first, second


@pytest.mark.parametrize(
    "reads",
    [
        [40, 40, 41],  # changes only after the walk was confirmed (a late, third look)
        [40, 41],  # changes right at the one confirming look
    ],
)
def test_a_late_remount_never_hands_over_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reads: list[int]
) -> None:
    """Whichever look first sees the remount, the listing is either trusted for everything
    or for nothing: never pruning skipped while the renumbering still runs on it."""
    share, nas_root, local_root, first, second = _split_show(tmp_path)
    ids = _scripted_mounts(monkeypatch, share)
    with _session() as session:
        library = _library(session, nas_root, local_root)
        _scan(session, library)
        _watch(session, first, 300.0)
        _watch(session, second, 120.0)

        first.unlink()  # season 1 deleted on the NAS...
        ids[:] = reads  # ...and the share remounted around this scan
        _scan(session, library)

        assert _progress(session, second) == 120.0
        if reads == [40, 41]:  # seen by the confirming look: the show is frozen
            assert _slot(session, second) == ("Show", 2, 1)
            assert _media(session, first) is not None


def test_a_folder_taken_out_of_the_library_is_pruned_even_if_its_files_remain(
    tmp_path: Path,
) -> None:
    disk_a, disk_b = tmp_path / "a", tmp_path / "b"
    _touch(disk_a / "Kept" / "Kept - 01.mkv")
    removed = _touch(disk_b / "Other" / "Other - 01.mkv")
    with _session() as session:
        library = _library(session, disk_a, disk_b)
        _scan(session, library)
        folder = session.scalar(select(LibraryFolder))
        session.delete(folder)
        session.commit()

        _scan(session, library)

        assert removed.exists()
        assert _media(session, removed) is None


def test_a_walk_error_skips_the_prune_for_that_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "lib"
    gone = _touch(root / "Show" / "Show - 01.mkv")
    _touch(root / "Show" / "Show - 02.mkv")
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        gone.unlink()

        real_walk = os.walk

        def failing_walk(top: Any, onerror: Any = None, **kwargs: Any) -> Iterator[Any]:
            onerror(OSError("the share stopped answering half-way"))
            yield from real_walk(top, onerror=onerror, **kwargs)

        monkeypatch.setattr(os, "walk", failing_walk)  # what the scanner walks with
        _scan(session, library)

        assert _media(session, gone) is not None


def test_a_shared_thumbnail_survives_removing_a_duplicate(
    tmp_path: Path, advance_clock: Clock
) -> None:
    root = tmp_path / "lib"
    keep = _touch(root / "Show" / "Show - 01 [A].mkv")
    duplicate = _touch(root / "Show" / "Show - 01 [B].mkv")
    data_dir = tmp_path / "data"
    with _session() as session:
        library = _library(session, root)
        _scan(session, library, data_dir)
        kept, dup = _media(session, keep), _media(session, duplicate)
        assert kept is not None and dup is not None and kept.episode_id == dup.episode_id
        thumb = _touch(data_dir / "thumbnails" / f"{kept.id}.jpg")
        kept.episode.thumbnail_path = str(thumb)
        session.commit()

        duplicate.unlink()
        _scan_past_grace(session, library, advance_clock, data_dir)
        assert _media(session, duplicate) is None
        assert thumb.exists()
        assert kept.episode.thumbnail_path == str(thumb)

        # Removing the file the thumbnail came from frees the reference for regeneration.
        _touch(duplicate)
        _scan(session, library, data_dir)
        keep.unlink()
        _scan_past_grace(session, library, advance_clock, data_dir)
        remaining = _media(session, duplicate)
        assert remaining is not None
        assert remaining.episode.thumbnail_path is None
        assert not thumb.exists()


def test_a_trashed_original_is_never_pruned_even_with_its_copy_out_of_sight(
    tmp_path: Path,
) -> None:
    """An original trashed by the old delete-original option: the stored flag alone keeps
    its record — whether its mp4 is on disk or briefly out of sight — so a copy that can't
    be seen for a moment never costs the entry, its history and the only playable copy."""
    root = tmp_path / "lib"
    trashed = _touch(root / "Show" / "Show - 01.mkv")
    unseen = _touch(root / "Show" / "Show - 02.mkv")
    _touch(root / "Show" / "Show - 03.mkv")
    data_dir = tmp_path / "data"
    with _session() as session:
        library = _library(session, root)
        _scan(session, library, data_dir)
        for path, copy_exists in ((trashed, True), (unseen, False)):
            media = _media(session, path)
            assert media is not None
            mp4 = data_dir / "normalized" / f"{media.id}.mp4"
            if copy_exists:
                _touch(mp4)
            media.normalized_path = str(mp4)
            media.original_deleted = True
            path.unlink()  # the old option sent it to the trash
        session.commit()

        _scan(session, library, data_dir)

        kept = _media(session, trashed)
        assert kept is not None and Path(str(kept.normalized_path)).is_file()
        assert _media(session, unseen) is not None  # its copy may only be out of sight


# --- the expected mount ------------------------------------------------------


def test_mountinfo_parsing_unescapes_and_keeps_the_top_mount() -> None:
    table = parse_mountinfo(
        "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"
        "40 1 0:50 / /nas2/my\\040share rw shared:3 - cifs //nas/media2 rw\n"
        "41 40 0:51 / /nas2/my\\040share rw - cifs //nas/other rw\n"
        "garbage line\n"
    )
    assert table["/"] == (1, "ext4")
    assert table["/nas2/my share"] == (41, "cifs")


def test_required_mounts_parse_and_reject_garbage() -> None:
    assert parse_required_mounts(" /media=cifs, /nas2/share=cifs ,") == (
        RequiredMount(Path("/media"), "cifs"),
        RequiredMount(Path("/nas2/share"), "cifs"),
    )
    assert parse_required_mounts("") == ()
    with pytest.raises(ValueError):
        parse_required_mounts("/media")


def test_an_unmounted_share_over_a_local_folder_prunes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, advance_clock: Clock
) -> None:
    """Already indexed; after an update the NAS is not mounted, but an (empty) local folder
    of the same name sits underneath. That must read as an outage, not an emptied library."""
    share = tmp_path / "share"
    root = share / "animek"
    episode = _touch(root / "Show" / "Show - 01.mkv")
    fstype = {"now": "cifs"}
    _require_mounts(
        monkeypatch,
        [RequiredMount(share, "cifs")],
        lambda: _mountinfo(share, fstype["now"]),
    )
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        assert root_available(root)

        episode.unlink()  # the bare local directory: listable, and empty
        fstype["now"] = "ext4"  # what the mount table shows once the share is gone
        _scan(session, library)
        assert _media(session, episode) is not None
        assert not root_available(root)

        fstype["now"] = "cifs"  # the share is really there, and really emptied
        _scan_past_grace(session, library, advance_clock)
        assert _media(session, episode) is None


def test_a_remount_during_the_walk_skips_the_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    share = tmp_path / "share"
    root = share / "animek"
    gone = _touch(root / "Show" / "Show - 01.mkv")
    _touch(root / "Show" / "Show - 02.mkv")
    reads = {"count": 0, "stable": True}

    def reader() -> str:
        reads["count"] += 1
        mount_id = 40 if reads["stable"] else 40 + reads["count"]  # new id every look
        return _mountinfo(share, "cifs", mount_id=mount_id)

    _require_mounts(monkeypatch, [RequiredMount(share, "cifs")], reader)
    with _session() as session:
        library = _library(session, root)
        _scan(session, library)
        assert _media(session, gone) is not None
        gone.unlink()
        reads["stable"] = False
        _scan(session, library)
        assert _media(session, gone) is not None

        def broken() -> str:
            raise OSError("mount table unreadable")

        monkeypatch.setattr(storage_module, "_read_mount_table", broken)
        _scan(session, library)
        assert _media(session, gone) is not None


def test_the_scan_never_holds_the_write_lock_while_reading_a_title(tmp_path: Path) -> None:
    """Reading a new file's title is slow on a NAS. If the scan held the write lock through
    it, a scan button pressed meanwhile failed with "database is locked" (an HTTP 500)."""
    root = tmp_path / "lib"
    for show in ("Alpha", "Beta"):
        for season in ("Season 1", "Season 2"):
            _touch(root / show / season / f"{show} - 01.mkv")
    database = tmp_path / "scan.db"
    engine = create_db_engine(database)
    init_db(engine)
    blocked: list[str] = []

    def probe_while_another_writer_waits(path: Path) -> str | None:
        other = sqlite3.connect(database, timeout=0.2)  # a short wait, like a busy request
        try:
            other.execute("BEGIN IMMEDIATE")  # take the write lock, as any writer does
            other.rollback()
        except sqlite3.OperationalError:
            blocked.append(path.name)
        finally:
            other.close()
        return None

    with create_session_factory(engine)() as session:
        library = _library(session, root)
        scan_library(session, library, title_prober=probe_while_another_writer_waits)
        assert len(session.scalars(select(MediaFile)).all()) == 4

    assert blocked == []


# --- the queue ---------------------------------------------------------------


def _file_factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(tmp_path / "queue.db")
    init_db(engine)
    return create_session_factory(engine)


def _scan_task(factory: sessionmaker[Session], root: Path) -> tuple[int, int]:
    with factory() as session:
        library = Library(path=str(root), name="A", kind=LibraryKind.ANIME)
        session.add(library)
        session.flush()
        task = Task(type=TaskType.SCAN, library_id=library.id)
        session.add(task)
        session.commit()
        return library.id, task.id


def _request_rescan(factory: sessionmaker[Session], library_id: int) -> None:
    """What a folder change does: save the request with it, then try to queue."""
    with factory() as session:
        library = session.get(Library, library_id)
        assert library is not None
        library.rescan_requested = True
        session.commit()
        normalize_module.enqueue_scan(session, library_id)


def _status(factory: sessionmaker[Session], task_id: int) -> JobStatus:
    with factory() as session:
        task = session.get(Task, task_id)
        assert task is not None
        return task.status


def _run_scan(factory: sessionmaker[Session], task_id: int, tmp_path: Path) -> None:
    registry = cast(MetadataRegistry, None)  # a scan never asks for metadata itself
    normalize_module._process_task(factory, task_id, tmp_path / "data" / "normalized", registry)


def test_a_rescan_requested_while_a_scan_runs_plans_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request lands while the scan is reading titles: its plan predates it, so the
    scan plans again before saving — and the second plan sees what the first did not."""
    root = tmp_path / "lib"
    _touch(root / "Show" / "Show - 01.mkv")
    factory = _file_factory(tmp_path)
    library_id, task_id = _scan_task(factory, root)
    late = root / "Show" / "Show - 02.mkv"
    plans: list[str] = []

    def title(path: Path) -> str | None:
        plans.append(path.name)
        if len(plans) == 1:
            _touch(late)  # arrives mid-scan...
            _request_rescan(factory, library_id)  # ...and a scan is asked for
        return None

    monkeypatch.setattr(scanner_module, "probe_container_title", title)
    _run_scan(factory, task_id, tmp_path)

    assert _status(factory, task_id) == JobStatus.DONE
    with factory() as session:
        names = {Path(path).name for path in session.scalars(select(MediaFile.path))}
        assert names == {"Show - 01.mkv", "Show - 02.mkv"}
        library = session.get(Library, library_id)
        assert library is not None and library.rescan_requested is False


def test_a_rescan_requested_just_after_a_scan_closes_is_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = _file_factory(tmp_path)
    library_id, task_id = _scan_task(factory, tmp_path / "lib")
    monkeypatch.setattr(scanner_module, "probe_container_title", lambda _p: None)
    _run_scan(factory, task_id, tmp_path)
    assert _status(factory, task_id) == JobStatus.DONE
    _request_rescan(factory, library_id)
    assert _status(factory, task_id) == JobStatus.PENDING


def test_a_saved_rescan_request_is_queued_on_startup(tmp_path: Path) -> None:
    factory = _file_factory(tmp_path)
    with factory() as session:
        library = Library(path=str(tmp_path), name="A", kind=LibraryKind.ANIME)
        library.rescan_requested = True  # saved, then the process stopped before queuing
        session.add(library)
        session.commit()
        assert normalize_module.enqueue_requested_scans(session) == 1
        task = session.scalar(select(Task).where(Task.type == TaskType.SCAN))
        assert task is not None and task.status == JobStatus.PENDING


def test_a_task_queued_while_the_worker_lets_go_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The queue looked empty and the worker still holds the lock when a caller commits a
    task and starts a worker — which is turned away. The holder must pick it up."""
    factory = _file_factory(tmp_path)
    with factory() as session:
        library = Library(path=str(tmp_path / "lib"), name="A", kind=LibraryKind.ANIME)
        session.add(library)
        session.commit()
        library_id = library.id
    output_dir = tmp_path / "data" / "normalized"
    registry = cast(MetadataRegistry, None)  # a thumbnail task never asks for metadata
    real_drain = normalize_module._drain
    queued: list[int] = []

    def drain_then_race(*args: Any) -> None:
        real_drain(*args)  # found the queue empty; the lock is still held here
        if queued:
            return
        with factory() as session:
            task = Task(type=TaskType.THUMBNAIL, library_id=library_id)
            session.add(task)
            session.commit()
            queued.append(task.id)
        normalize_module.run_worker(factory, output_dir, registry)  # turned away

    monkeypatch.setattr(normalize_module, "_drain", drain_then_race)
    normalize_module.run_worker(factory, output_dir, registry)

    assert queued and _status(factory, queued[0]) == JobStatus.DONE


# --- API -----------------------------------------------------------------------


def _client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(Settings(database_path=tmp_path / "var" / "t.db")))


def _create(client: TestClient, path: Path) -> dict[str, Any]:
    response = client.post(
        "/api/libraries", json={"path": str(path), "name": "Anime", "kind": "anime"}
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


def test_folders_are_added_checked_and_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk_a, disk_b = tmp_path / "a", tmp_path / "b"
    _touch(disk_a / "Alpha" / "Alpha - 01.mkv")
    _touch(disk_b / "Beta" / "Beta - 01.mkv")
    (tmp_path / "other").mkdir()
    client = _client(tmp_path)
    library = _create(client, disk_a)
    url = f"/api/libraries/{library['id']}/folders"

    assert client.post(url, json={"path": str(tmp_path / "nope")}).status_code == 400
    for clash in (disk_a, disk_a / "Alpha", tmp_path, disk_a / ".." / "a"):
        assert client.post(url, json={"path": str(clash)}).status_code == 409, clash
    mount_point = (tmp_path / "other").resolve()
    monkeypatch.setattr(os.path, "ismount", lambda p: Path(p) == mount_point)
    assert client.post(url, json={"path": str(tmp_path / "other")}).status_code == 400

    added = client.post(url, json={"path": str(disk_b / "x" / "..")})  # stored normalized
    assert added.status_code == 201, added.text
    folders = added.json()["extra_folders"]
    assert [Path(folder["path"]) for folder in folders] == [disk_b.resolve()]
    # The add queued a scan, so the second disk's show is already there.
    titles = {s["title"] for s in client.get(f"/api/libraries/{library['id']}/series").json()}
    assert titles == {"Alpha", "Beta"}
    # A second library can't claim the folder either.
    second = client.post("/api/libraries", json={"path": str(disk_b), "name": "X", "kind": "anime"})
    assert second.status_code == 409

    disk_b.rename(tmp_path / "b-unplugged")
    listed = client.get("/api/libraries").json()[0]
    assert listed["available"] is False
    assert listed["extra_folders"][0]["available"] is False
    (tmp_path / "b-unplugged").rename(disk_b)

    removed = client.delete(f"{url}/{folders[0]['id']}")
    assert removed.status_code == 200, removed.text
    assert removed.json()["extra_folders"] == []
    titles = {s["title"] for s in client.get(f"/api/libraries/{library['id']}/series").json()}
    assert titles == {"Alpha"}


def test_removing_a_folder_asks_before_dropping_local_only_copies(tmp_path: Path) -> None:
    disk_a, disk_b = tmp_path / "a", tmp_path / "b"
    _touch(disk_a / "Alpha" / "Alpha - 01.mkv")
    original = _touch(disk_b / "Beta" / "Beta - 01.mkv")
    client = _client(tmp_path)
    library = _create(client, disk_a)
    url = f"/api/libraries/{library['id']}/folders"
    folder_id = client.post(url, json={"path": str(disk_b)}).json()["extra_folders"][0]["id"]

    factory = client.app.state.session_factory  # type: ignore[attr-defined]
    with factory() as session:
        media = session.scalar(
            select(MediaFile).where(MediaFile.path == str(original.resolve()))
        )
        assert media is not None
        copy = _touch(tmp_path / "data" / "normalized" / f"{media.id}.mp4")
        media.normalized_path = str(copy)
        media.original_deleted = True
        session.commit()
    original.unlink()

    refused = client.delete(f"{url}/{folder_id}")
    assert refused.status_code == 409
    assert refused.json()["detail"] == {"code": "local_copies", "count": 1}

    confirmed = client.delete(f"{url}/{folder_id}", params={"confirm_local_copies": "true"})
    assert confirmed.status_code == 200
    with factory() as session:
        assert session.scalar(select(Episode).join(MediaFile)) is not None  # Alpha stays
        assert (
            session.scalar(select(MediaFile).where(MediaFile.path == str(original.resolve())))
            is None
        )


def test_playback_blames_the_extra_folder_whose_disk_is_gone(tmp_path: Path) -> None:
    disk_a, disk_b = tmp_path / "a", tmp_path / "b"
    _touch(disk_a / "Alpha" / "Alpha - 01.mkv")
    _touch(disk_b / "Beta" / "Beta - 01.mkv")
    client = _client(tmp_path)
    library = _create(client, disk_a)
    client.post(f"/api/libraries/{library['id']}/folders", json={"path": str(disk_b)})
    series = client.get(f"/api/libraries/{library['id']}/series").json()
    beta = next(s for s in series if s["title"] == "Beta")
    episode_id = client.get(f"/api/series/{beta['id']}").json()["seasons"][0]["episodes"][0]["id"]

    disk_b.rename(tmp_path / "b-unplugged")  # the primary folder is still fine

    response = client.get(f"/api/episodes/{episode_id}/playback")
    assert response.status_code == 503

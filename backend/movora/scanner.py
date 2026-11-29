"""Scan a library's folders, parse file names and populate the media hierarchy.

Idempotent: a media file already indexed (by path) is skipped, so re-scanning a
library only adds what is new.

A library may span several folders (e.g. the same kind of content on two disks). Each
folder is judged on its own: one that can't be reached — or whose walk hit an I/O error —
is left exactly as indexed (nothing pruned, and the shows that have files on it are not
re-numbered either), while the reachable ones are scanned as usual.

A file missing from a reachable folder is not dropped on sight. It is marked
(``missing_since`` + the mount it was seen missing on) and dropped only once it has stayed
missing for ``MISSING_GRACE`` on that same mount — at least two scans apart. Until then it
holds its place (a "ghost"): its season still counts and its episode keeps its slot, so
nothing is renumbered or merged onto it. Seeing it again, the folder becoming unreachable,
or a remount all reset the clock.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from movora.artifacts import (
    assets_dir,
    media_file_artifact_paths,
    release_episode_thumbnail,
    remember_media_roots,
    remove_tree,
    unlink_paths,
)
from movora.db.models import (
    Episode,
    EpisodeMapping,
    Library,
    LibraryFolder,
    LibraryKind,
    MediaFile,
    Season,
    Series,
    WatchState,
)
from movora.domain import ParsedFields
from movora.ffprobe import probe_container_title
from movora.interfaces import ParserStrategy
from movora.parsing import parser_for
from movora.storage import mount_state, root_for, storage_available

MEDIA_EXTENSIONS = {".mkv", ".mp4", ".m4v", ".avi", ".webm"}
# Sub-folders that hold extras/menus/credits, not numbered episodes — skipped.
EXTRA_DIRS = {
    "extra", "extras", "extrák", "extrak", "special", "specials", "sp",
    "menu", "menus", "bd menu", "bd menü", "ncop", "nced", "nc", "creditless",
    "pv", "cm", "bonus", "scans", "scan",
}

TitleProber = Callable[[Path], str | None]
ProgressFn = Callable[[int, int], None]  # (done, total)
Slot = tuple[str, int, int]  # (series title, season number, episode number)

# How long a file must stay missing — on the same mount, the folder reachable throughout —
# before its record and everything generated from it are dropped.
MISSING_GRACE = timedelta(minutes=15)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(moment: datetime | None) -> datetime | None:
    """SQLite hands datetimes back naive; they are stored in UTC."""
    if moment is None or moment.tzinfo is not None:
        return moment
    return moment.replace(tzinfo=timezone.utc)


def _mount_key(token: tuple[int, str] | None) -> str:
    """A mount instance as stored in ``missing_mount`` ("" where no mount is required)."""
    return "" if token is None else f"{token[0]}:{token[1]}"


@dataclass
class _RootWalk:
    """One library folder as this scan found it."""

    root: Path
    # Its expected mount was in place, it listed, and the walk finished without an I/O
    # error. Only a healthy folder is indexed from, and only a healthy one may be pruned.
    healthy: bool
    mount_token: tuple[int, str] | None
    files: list[Path]


@dataclass
class _Candidate:
    path: Path
    root: Path
    fields: ParsedFields
    title: str


@dataclass
class _Target:
    candidate: _Candidate
    season: int
    number: int
    end_number: int | None

    @property
    def slot(self) -> Slot:
        return (self.candidate.title, self.season, self.number)


class PlanStale(Exception):
    """What the plan was built on changed while it was being made (a share remounted, a
    file the plan would drop came back): it must be made again."""


@dataclass(frozen=True)
class Placement:
    """Where a file or an episode goes: its series title, season and episode number."""

    title: str
    season: int
    number: int
    end_number: int | None
    episode_title: str | None = None  # the file's container title, for a newly made episode

    @property
    def slot(self) -> Slot:
        return (self.title, self.season, self.number)


@dataclass
class ScanPlan:
    """Everything one scan will change, as plain data (ids and paths, no ORM objects).

    Worked out with no write transaction open — the walk, the title reads and the rest of
    the slow disk I/O all happen while planning — and then applied in one short
    transaction (``apply_scan``), so other writers never wait on the NAS. Being plain
    data, a plan can be applied in a fresh session, and applied again if the first try
    lost a race for the write lock.
    """

    library_id: int
    now: datetime = field(default_factory=lambda: _now())
    doomed: list[int] = field(default_factory=list)  # media files to drop
    # Missing past the grace: the mark each was dropped on, re-checked under the lock.
    doomed_since: dict[int, datetime] = field(default_factory=dict)
    marks: dict[int, str] = field(default_factory=dict)  # newly missing: id -> mount key
    unmarks: list[int] = field(default_factory=list)  # back on disk, or its folder is down
    vacated: list[int] = field(default_factory=list)  # episodes left with no file
    renames: dict[int, str] = field(default_factory=dict)  # media file id -> its new path
    restored: list[int] = field(default_factory=list)  # originals found back on disk
    relocations: dict[int, Placement] = field(default_factory=dict)  # episode id -> slot
    end_updates: dict[int, int | None] = field(default_factory=dict)  # episode id -> range
    moves: list[tuple[int, Placement]] = field(default_factory=list)  # media file id -> slot
    new_files: list[tuple[str, Placement]] = field(default_factory=list)
    # Per doomed record: its generated files.
    artifacts: dict[int, list[Path]] = field(default_factory=dict)
    asset_dirs: dict[int, Path] = field(default_factory=dict)
    # What the plan rests on, to re-check right before it is saved (see still_holds).
    mounts: list[tuple[Path, tuple[int, str] | None]] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)  # doomed files under a prunable folder
    removed: list[int] = field(default_factory=list)  # set by apply_scan: really dropped


def scan_library(
    session: Session,
    library: Library,
    title_prober: TitleProber | None = None,
    on_progress: ProgressFn | None = None,
    data_dir: Path | None = None,
) -> list[int]:
    """Index new media files under the library's folders. Returns the ids of the files added.

    Series are grouped by the top-level folder under a library folder (the usual
    "one folder per show" layout), not by per-file title parsing — so extras and
    inconsistent file names don't spawn a series each. Extras sub-folders are skipped.
    The same show folder on two library folders is one series.

    Three phases: plan (all the slow I/O, no write transaction), apply (one short
    transaction), then delete the generated files of what was dropped — after the commit,
    so the database never waits on file deletion either.
    """
    plan: ScanPlan | None = None
    for _ in range(_REPLANS_MAX):
        try:
            candidate = plan_scan(session, library, title_prober, on_progress, data_dir)
        except PlanStale:
            continue
        if still_holds(candidate):
            plan = candidate
            break
    if plan is None:  # still changing after every try: index nothing rather than guess
        return []
    new_ids = apply_scan(session, plan)
    session.commit()
    remove_scan_artifacts(plan)
    return new_ids


_REPLANS_MAX = 5  # a library this restless during one scan is applied as last seen


def plan_scan(
    session: Session,
    library: Library,
    title_prober: TitleProber | None = None,
    on_progress: ProgressFn | None = None,
    data_dir: Path | None = None,
) -> ScanPlan:
    """Phase 1: read the folders and the index, decide every change. Writes nothing."""
    prober = title_prober or probe_container_title
    parser = parser_for(library.kind)
    roots = _current_roots(session, library)
    remember_media_roots(roots)  # whatever happens, nothing under these is ever deleted
    walks = [_walk_root(root) for root in roots]
    # Confirm each listing once, before anything is built on it: a share can come off (or
    # be swapped for another mount) while it is walked, and a listing taken across such a
    # change must neither renumber a show nor prune it. This one answer decides all three
    # — what is pruned, what is indexed, and which shows are frozen.
    for walk in walks:
        if walk.healthy and not _listing_still_valid(walk):
            walk.healthy = False
    prunable = [walk.root for walk in walks if walk.healthy]
    failed = [walk.root for walk in walks if not walk.healthy]
    on_disk = {str(path) for walk in walks if walk.healthy for path in walk.files}

    plan = ScanPlan(library_id=library.id)
    indexed = _library_media_files(session, library.id)
    by_path = {media_file.path: media_file for media_file in indexed}
    # A show with files on a folder we can't see right now is frozen for this scan: its
    # season numbering would be worked out from half its folders, and re-mapping on that
    # basis would move (and merge) episodes that are perfectly fine.
    frozen = {
        media_file.episode.season.series_id
        for media_file in indexed
        if root_for(Path(media_file.path), failed) is not None
    }
    absence = _find_missing(indexed, roots, prunable, failed, on_disk)
    plan.unmarks = [media_file.id for media_file in absence.cleared]
    plan.restored = [
        media_file.id
        for media_file in indexed
        if media_file.original_deleted and media_file.path in on_disk
    ]

    series_by_title = {
        series.title: series
        for series in session.scalars(select(Series).where(Series.library_id == library.id))
    }
    candidates: list[_Candidate] = []
    for walk in walks:
        if not walk.healthy:
            continue
        for path in walk.files:
            fields = parser.parse(path.name)
            title = _series_title(path, walk.root, parser, fields, library.kind)
            known = series_by_title.get(title)
            if known is not None and known.id in frozen:
                continue
            candidates.append(_Candidate(path, walk.root, fields, title))

    # An unambiguous rename keeps its record — same id, so its normalized copy, variants
    # and episode (with the watch progress) stay with it — instead of a delete plus a new
    # file. It has to be paired before any slot is handed out, or a new file landing on
    # the old slot would inherit someone else's progress.
    existing_for = {path: media_file for path, media_file in by_path.items()}
    renamed: set[int] = set()
    for media_file, candidate in _pair_renames(
        [*absence.left, *absence.absent], candidates, by_path, prunable, parser, library.kind
    ):
        renamed.add(media_file.id)
        plan.renames[media_file.id] = str(candidate.path)
        existing_for[str(candidate.path)] = media_file

    doomed = [media_file for media_file in absence.left if media_file.id not in renamed]
    ghosts: list[_Candidate] = []
    mount_of = {walk.root: _mount_key(walk.mount_token) for walk in walks if walk.healthy}
    for media_file in absence.absent:
        if media_file.id in renamed:
            continue
        path = Path(media_file.path)
        root = root_for(path, prunable)
        assert root is not None  # absent = missing from a healthy folder
        mount = mount_of[root]
        since = _as_utc(media_file.missing_since)
        if since is not None and media_file.missing_mount == mount:
            if plan.now - since >= MISSING_GRACE:
                doomed.append(media_file)
                plan.doomed_since[media_file.id] = since
                continue
        else:  # newly missing, or the share was remounted since: the clock starts now
            plan.marks[media_file.id] = mount
        fields = parser.parse(path.name)
        title = _series_title(path, root, parser, fields, library.kind)
        known = series_by_title.get(title)
        if known is None or known.id not in frozen:
            ghosts.append(_Candidate(path, root, fields, title))

    targets = _plan_targets(
        candidates, _load_mappings(session, library.id), series_by_title, ghosts
    )
    doomed_ids = {media_file.id for media_file in doomed}
    relocated = _plan_relocations(session, library.id, targets, existing_for, doomed_ids, plan)

    total = len(targets)
    for index, target in enumerate(targets, start=1):
        if on_progress is not None:
            on_progress(index, total)
        path = target.candidate.path
        existing = existing_for.get(str(path))
        if existing is not None:
            if existing.episode_id in relocated or _slot_of(existing.episode) == target.slot:
                continue  # moves with its whole episode, or stays where it is
            plan.moves.append((existing.id, _placement(target, prober(path))))
            continue
        plan.new_files.append((str(path), _placement(target, prober(path))))

    plan.doomed = sorted(doomed_ids)
    plan.mounts = [(walk.root, walk.mount_token) for walk in walks if walk.healthy]
    plan.gone = [
        media_file.path
        for media_file in doomed
        if root_for(Path(media_file.path), prunable) is not None
    ]
    for media_file in doomed:
        if data_dir is not None:
            plan.artifacts[media_file.id] = media_file_artifact_paths(media_file, data_dir)
            plan.asset_dirs[media_file.id] = assets_dir(media_file.id, data_dir)
    # Reading titles can take minutes on a NAS: confirm the plan still holds before handing
    # it over (the saver confirms it once more, right before taking the write lock).
    if not still_holds(plan):
        raise PlanStale()
    return plan


def still_holds(plan: ScanPlan) -> bool:
    """Is what the plan rests on still true? The same mounts under each folder, and every
    file it would drop still gone — a share remounted or a file back must not lose an
    entry, its history and its mp4. Filesystem and mount table only, so it runs outside
    any write transaction."""
    for root, token in plan.mounts:
        state = mount_state(root)
        if not state.ok or state.token != token or not storage_available(root):
            return False
    return not any(Path(path).is_file() for path in plan.gone)


def apply_scan(session: Session, plan: ScanPlan) -> list[int]:
    """Phase 2: apply a plan in the current transaction — no I/O, no commit. Returns the
    ids of the media files added."""
    library = session.get(Library, plan.library_id)
    if library is None:
        return []
    plan.removed = []
    for media_file_id in plan.doomed:
        media_file = session.get(MediaFile, media_file_id)
        # Read under the lock: a record whose original was trashed by the old (removed)
        # delete-original option lives on only as Movora's copy, and is never pruned.
        if media_file is None or media_file.original_deleted:
            continue
        since = plan.doomed_since.get(media_file_id)
        if since is not None and _as_utc(media_file.missing_since) != since:
            continue  # another scan reset its clock (it came back, or its folder went down)
        release_episode_thumbnail(media_file)
        session.delete(media_file)
        plan.removed.append(media_file_id)
    session.flush()
    for episode_id in plan.vacated:
        # Its content is gone: it goes with its progress, and no new file inherits it.
        episode = session.get(Episode, episode_id)
        if episode is not None:
            # Reload the collection first: the files just deleted are still listed in it,
            # and the delete-orphan cascade would try to delete them a second time. A file
            # kept above (a trashed original's copy) keeps its episode.
            session.expire(episode, ["media_files"])
            if not episode.media_files:
                session.delete(episode)
    session.flush()
    for media_file_id, path in plan.renames.items():
        media_file = session.get(MediaFile, media_file_id)
        if media_file is not None:
            media_file.path = path
            media_file.missing_since = media_file.missing_mount = None
    for media_file_id, mount in plan.marks.items():
        media_file = session.get(MediaFile, media_file_id)
        if media_file is not None:
            media_file.missing_since = plan.now
            media_file.missing_mount = mount
    for media_file_id in plan.unmarks:
        media_file = session.get(MediaFile, media_file_id)
        if media_file is not None:
            media_file.missing_since = media_file.missing_mount = None
    for media_file_id in plan.restored:
        # The original is on disk after all (its trash step failed half-way): playback
        # must take subtitles and fonts from it again, not from the preserved copies.
        media_file = session.get(MediaFile, media_file_id)
        if media_file is not None:
            media_file.original_deleted = False
    for episode_id, placement in plan.relocations.items():
        episode = session.get(Episode, episode_id)
        if episode is None:
            continue
        series = _get_or_create_series(session, library, placement.title)
        episode.season = _get_or_create_season(session, series, placement.season)
        episode.number = placement.number
        episode.end_number = placement.end_number
    for episode_id, end_number in plan.end_updates.items():
        episode = session.get(Episode, episode_id)
        if episode is not None:
            episode.end_number = end_number  # keep the range in sync on re-scan
    session.flush()
    for media_file_id, placement in plan.moves:
        media_file = session.get(MediaFile, media_file_id)
        if media_file is None:
            continue
        # Re-scan reconciles: move the file if its season/episode mapping changed,
        # keeping the media_file id so the normalized output stays linked.
        episode = _episode_at(session, library, placement)
        if media_file.episode_id != episode.id:
            _migrate_watch_state(session, media_file.episode_id, episode.id)
            _migrate_thumbnail(media_file, episode)
            media_file.episode = episode
    new_files: list[MediaFile] = []
    for path, placement in plan.new_files:
        media_file = MediaFile(episode=_episode_at(session, library, placement), path=path)
        session.add(media_file)
        new_files.append(media_file)
    session.flush()
    prune_empty(session, library.id)
    return [media_file.id for media_file in new_files]


def remove_scan_artifacts(plan: ScanPlan) -> None:
    """Phase 3, after the commit: delete the generated files of the dropped records."""
    # Only the records the save really dropped: one it kept keeps its mp4 — which may be
    # the only playable copy left.
    for media_file_id in plan.removed:
        unlink_paths(plan.artifacts.get(media_file_id, []))
        directory = plan.asset_dirs.get(media_file_id)
        if directory is not None:
            remove_tree(directory)


def _placement(target: _Target, episode_title: str | None = None) -> Placement:
    return Placement(
        target.candidate.title, target.season, target.number, target.end_number, episode_title
    )


def _episode_at(session: Session, library: Library, placement: Placement) -> Episode:
    """The episode at a slot (keeping its range in sync), made if there is none yet."""
    series = _get_or_create_series(session, library, placement.title)
    season = _get_or_create_season(session, series, placement.season)
    return _get_or_create_episode(
        session, season, placement.number, placement.episode_title, placement.end_number
    )


def _current_roots(session: Session, library: Library) -> list[Path]:
    """The library's folders, read fresh — the list may have changed since the library
    object was loaded (a folder added or removed while this scan was queued)."""
    extra = session.scalars(
        select(LibraryFolder.path)
        .where(LibraryFolder.library_id == library.id)
        .order_by(LibraryFolder.id)
    )
    return [Path(library.path), *(Path(path) for path in extra)]


def _walk_root(root: Path) -> _RootWalk:
    state = mount_state(root)
    if not state.ok or not storage_available(root):
        return _RootWalk(root, healthy=False, mount_token=None, files=[])
    errors: list[OSError] = []
    files: list[Path] = []
    # os.walk reports unreadable directories instead of skipping them silently, so a share
    # that fails half-way through is noticed and the folder is not pruned on a partial view.
    for directory, subdirs, names in os.walk(root, onerror=errors.append):
        subdirs.sort()
        for name in names:
            path = Path(directory) / name
            if path.suffix.lower() in MEDIA_EXTENSIONS and not _is_extra(path, root):
                files.append(path)
    return _RootWalk(root, healthy=not errors, mount_token=state.token, files=sorted(files))


def _listing_still_valid(walk: _RootWalk) -> bool:
    """The folder is still on the very mount it was walked on, and still lists."""
    if not walk.healthy:
        return False
    state = mount_state(walk.root)
    return state.ok and state.token == walk.mount_token and storage_available(walk.root)


def _library_media_files(session: Session, library_id: int) -> list[MediaFile]:
    return list(
        session.scalars(
            select(MediaFile)
            .join(Episode)
            .join(Season)
            .join(Series)
            .where(Series.library_id == library_id)
        )
    )


def _plan_targets(
    candidates: list[_Candidate],
    mappings: dict[tuple[int, int], EpisodeMapping],
    series_by_title: dict[str, Series],
    ghosts: list[_Candidate] | None = None,
) -> list[_Target]:
    """Pass 1: where every file belongs, worked out before anything is changed. Files seen
    missing but still within the grace (``ghosts``) count for the season numbering — a
    season folder briefly out of sight doesn't shift the next one onto its number — but
    get no target of their own: they don't move."""
    season_index = _season_map([*candidates, *(ghosts or [])])
    special_next: dict[str, int] = {}  # per-show running number for Season 0 episodes
    targets: list[_Target] = []
    for candidate in candidates:
        fields = candidate.fields
        series = series_by_title.get(candidate.title)
        # A metadata-set absolute->season/episode override (from season_split) wins for a
        # file that has no explicit season of its own — its number is an absolute one.
        # A special's number counts within Season 0, so it is never an absolute one.
        mapping = None
        if (
            series is not None
            and fields.season is None
            and fields.episode is not None
            and not fields.special
        ):
            mapping = mappings.get((series.id, fields.episode))
        season = (
            mapping.season_number
            if mapping is not None
            else _season_number(candidate, season_index)
        )
        end_number: int | None = None
        if season == 0:  # specials: number sequentially so OVAs/movies don't collide
            special_next[candidate.title] = special_next.get(candidate.title, 0) + 1
            number = special_next[candidate.title]
        elif mapping is not None:
            number = mapping.episode_number
        else:
            number = fields.episode or 1
            end_number = fields.episode_end  # multi-episode file (E01-E02) -> labelled 1-2
        targets.append(_Target(candidate, season, number, end_number))
    return targets


RenameKey = tuple[str, str, int | None, int | None, int | None, bool]


def _rename_key(path: Path, title: str, fields: ParsedFields) -> RenameKey:
    # The physical folder and the show it belongs to come first: the parsed numbers alone
    # are the same for "Show - 01.mkv", "Show - 01 v2.mkv" and "Another Show - 01.mkv".
    return (
        str(path.parent), title, fields.season, fields.episode, fields.episode_end,
        fields.special,
    )


def _pair_renames(
    missing: list[MediaFile],
    candidates: list[_Candidate],
    by_path: dict[str, MediaFile],
    prunable: list[Path],
    parser: ParserStrategy,
    kind: LibraryKind,
) -> list[tuple[MediaFile, _Candidate]]:
    """Missing records matched to newly found files that are plainly the same file under
    a new name: same folder, same show, same parsed season/episode — and exactly one of
    each for that key. Anything less certain is no rename: nothing is inherited."""
    gone: dict[RenameKey, list[MediaFile]] = {}
    for media_file in missing:
        path = Path(media_file.path)
        root = root_for(path, prunable)
        if root is None:
            continue  # its folder left the library: never the source of a rename
        fields = parser.parse(path.name)
        title = _series_title(path, root, parser, fields, kind)
        gone.setdefault(_rename_key(path, title, fields), []).append(media_file)
    arrived: dict[RenameKey, list[_Candidate]] = {}
    for candidate in candidates:
        if str(candidate.path) not in by_path:
            key = _rename_key(candidate.path, candidate.title, candidate.fields)
            arrived.setdefault(key, []).append(candidate)
    return [
        (records[0], arrived[key][0])
        for key, records in gone.items()
        if len(records) == 1 and len(arrived.get(key, [])) == 1
    ]


def _plan_relocations(
    session: Session,
    library_id: int,
    targets: list[_Target],
    existing_for: dict[str, MediaFile],
    doomed_ids: set[int],
    plan: ScanPlan,
) -> set[int]:
    """Decide which episodes move as a whole, so their watch progress, thumbnail and title
    travel with the content. Writes nothing — fills ``plan``. Returns the moved ids.

    Moving file by file instead would land a file on the episode still sitting at its
    target slot — merging two episodes' progress — whenever a renumbering shifts several
    seasons at once (a new season folder that sorts first). File-level moves remain for
    the cases that need them: an episode that splits, or two different episodes that
    really end up on one slot. An episode whose files are all being dropped holds no
    slot: it is removed (``plan.vacated``), so neither a moving episode nor a new file
    lands on it and inherits a deleted episode's progress.
    """
    episodes = list(
        session.scalars(
            select(Episode)
            .join(Season)
            .join(Series)
            .where(Series.library_id == library_id)
            .options(selectinload(Episode.media_files))
        )
    )
    remaining = {
        episode.id: sum(1 for media_file in episode.media_files if media_file.id not in doomed_ids)
        for episode in episodes
    }
    plan.vacated = [episode.id for episode in episodes if remaining[episode.id] == 0]
    moving: dict[int, list[_Target]] = {}
    for target in targets:
        media_file = existing_for.get(str(target.candidate.path))
        if media_file is None:
            continue
        episode = media_file.episode
        if _slot_of(episode) == target.slot:
            plan.end_updates[episode.id] = target.end_number
            continue
        moving.setdefault(episode.id, []).append(target)
    relocation: dict[int, _Target] = {
        episode_id: items[0]
        for episode_id, items in moving.items()
        if len({item.slot for item in items}) == 1 and len(items) == remaining[episode_id]
    }
    occupants: dict[Slot, set[int]] = {}
    for episode in episodes:
        if remaining[episode.id] > 0:
            occupants.setdefault(_slot_of(episode), set()).add(episode.id)
    # Drop relocations whose target stays taken; repeat, since an episode that no longer
    # moves keeps occupying its own slot, which may be another one's target.
    changed = True
    while changed:
        changed = False
        claims: dict[Slot, int] = {}
        for target in relocation.values():
            claims[target.slot] = claims.get(target.slot, 0) + 1
        for episode_id, target in list(relocation.items()):
            staying = occupants.get(target.slot, set()) - relocation.keys()
            if staying or claims[target.slot] > 1:
                del relocation[episode_id]
                changed = True
    for episode_id, target in relocation.items():
        plan.relocations[episode_id] = _placement(target)
    return set(relocation)


@dataclass
class _Absence:
    left: list[MediaFile]  # its folder left the library: dropped right away
    absent: list[MediaFile]  # missing from a healthy folder: watched, then dropped
    cleared: list[MediaFile]  # marked missing, but back on disk or its folder is down


def _find_missing(
    indexed: list[MediaFile],
    roots: list[Path],
    prunable: list[Path],
    failed: list[Path],
    on_disk: set[str],
) -> _Absence:
    """Records whose file has vanished (deleted/renamed), so stale entries don't linger;
    ``prune_empty`` then clears the emptied episodes/seasons/series.

    Safety, per folder: if a folder's storage doesn't answer (or its expected mount is
    gone), the drive is offline rather than every file on it deleted — never wipe its
    entries and their watch history then, and reset any missing-clock running on it.
    A file gone from a folder that does answer really was removed, and its entry has to
    go, or it would linger as a card that plays nothing — but it is watched first (see
    ``MISSING_GRACE``). A file under none of the library's folders belonged to a folder
    taken out of the library, so it goes at once.
    Never dropped: a record whose original was sent to the trash by the old (removed)
    delete-original option — the stored flag alone decides, no file is looked at, so a
    copy that is briefly out of sight can't let it go.
    """
    absence = _Absence(left=[], absent=[], cleared=[])
    for media_file in indexed:
        if media_file.original_deleted:
            continue
        path = Path(media_file.path)
        root = root_for(path, roots)
        if root is None:
            absence.left.append(media_file)
        elif root in prunable and media_file.path not in on_disk and not path.is_file():
            absence.absent.append(media_file)
        elif media_file.missing_since is not None and (root in prunable or root in failed):
            absence.cleared.append(media_file)
    return absence


def _slot_of(episode: Episode) -> Slot:
    return (episode.season.series.title, episode.season.number, episode.number)


def _load_mappings(
    session: Session, library_id: int
) -> dict[tuple[int, int], EpisodeMapping]:
    """Absolute->season/episode overrides for the library's series, keyed (series id,
    absolute number). Written by ``season_split`` after metadata resolves the seasons."""
    return {
        (mapping.series_id, mapping.absolute_number): mapping
        for mapping in session.scalars(
            select(EpisodeMapping)
            .join(Series, Series.id == EpisodeMapping.series_id)
            .where(Series.library_id == library_id)
        )
    }


def _migrate_thumbnail(media_file: MediaFile, new_episode: Episode) -> None:
    """Thumbnails are extracted per media file (``thumbnails/<id>.jpg``) but stored on the
    episode. When the file that produced the old slot's thumbnail moves away, the image
    follows it: the new episode adopts it (unless it has one) and the old slot drops it,
    so the thumbnail task regenerates the old slot's image from the files that stay."""
    old_episode = media_file.episode
    thumbnail = old_episode.thumbnail_path
    if thumbnail is None or Path(thumbnail).name != f"{media_file.id}.jpg":
        return
    if new_episode.thumbnail_path is None:
        new_episode.thumbnail_path = thumbnail
    old_episode.thumbnail_path = None


def _migrate_watch_state(session: Session, old_episode_id: int, new_episode_id: int) -> None:
    """Move watch progress when a re-scan re-maps a file to a different episode, so a
    partly-watched episode's progress isn't stranded on the soon-to-be-pruned old episode."""
    for state in session.scalars(
        select(WatchState).where(WatchState.episode_id == old_episode_id)
    ):
        target = session.scalar(
            select(WatchState).where(
                WatchState.user_id == state.user_id,
                WatchState.episode_id == new_episode_id,
            )
        )
        if target is None:
            state.episode_id = new_episode_id  # no row on the new episode -> just re-point
        else:  # both exist (unique user+episode): keep the furthest progress, drop the dup
            target.position_seconds = max(target.position_seconds, state.position_seconds)
            target.watched = target.watched or state.watched
            session.delete(state)
    session.flush()


def prune_empty(session: Session, library_id: int) -> None:
    """Delete episodes/seasons/series left empty after a reconcile, bottom-up.

    expire_all() after each level refreshes the parents' stale child collections, so the
    next level's delete-orphan cascade doesn't try to re-delete an already-deleted row.
    """
    for episode in session.scalars(
        select(Episode)
        .join(Season)
        .join(Series)
        .where(Series.library_id == library_id, ~Episode.media_files.any())
    ):
        session.delete(episode)
    session.flush()
    session.expire_all()
    for season in session.scalars(
        select(Season).join(Series).where(Series.library_id == library_id, ~Season.episodes.any())
    ):
        session.delete(season)
    session.flush()
    session.expire_all()
    for series in session.scalars(
        select(Series).where(Series.library_id == library_id, ~Series.seasons.any())
    ):
        session.delete(series)


def _is_extra(path: Path, root: Path) -> bool:
    for folder in path.relative_to(root).parts[:-1]:
        # tolerate ordering prefixes like "00. Extrák"
        normalized = re.sub(r"^\d+[\s.\-_]*", "", folder).strip().lower()
        if normalized in EXTRA_DIRS:
            return True
    return False


def _series_title(
    path: Path, root: Path, parser: ParserStrategy, fields: ParsedFields, kind: LibraryKind
) -> str:
    """Group by the top-level folder under the library; else parse the file name.

    Anime release folders ("Title (BD…)") clean well with the heuristic; film/series
    use scene names ("Gladiator.2000.Extended.2160p…"), so guessit cleans those better.
    """
    relative = path.relative_to(root)
    for folder in relative.parts[1:-1]:
        # A spin-off bundled inside the box is a different show: title it from its own
        # file names so it doesn't inherit (and collide with) the main series.
        if _SPINOFF_FOLDER.search(folder) and fields.title:
            return fields.title
    if len(relative.parts) > 1:
        folder = relative.parts[0]
        if kind is LibraryKind.ANIME:
            return _clean_folder_title(folder)
        return parser.parse(folder).title or _clean_folder_title(folder)
    return fields.title or path.stem


def _season_map(candidates: list[_Candidate]) -> dict[tuple[str, str], int]:
    """Number the sub-folders of each show in sorted order (Railgun / Railgun S / T...).

    Anime box-sets name seasons by the title suffix, not "S01/S02", so when no
    explicit marker exists the season is the position of the sub-folder. Keyed by the
    series title the scanner groups by — not the raw folder name — so two release folders
    of one show ("Show [Release A]", "Show [Release B]"), on one disk or two, share one
    numbering. Seasons that files or folders name explicitly ("Season 1", "S02E05") are
    reserved first and skipped by the positional numbering, so an unmarked folder never
    lands on a season an explicit one already holds.
    """
    shows: dict[str, dict[str, list[_Candidate]]] = {}
    reserved: dict[str, set[int]] = {}
    for candidate in candidates:
        explicit = _explicit_season(candidate)
        if explicit is not None and explicit > 0:
            reserved.setdefault(candidate.title, set()).add(explicit)
        parts = candidate.path.relative_to(candidate.root).parts
        if len(parts) >= 3:  # show / season-folder / … / file
            shows.setdefault(candidate.title, {}).setdefault(parts[1], []).append(candidate)
    result: dict[tuple[str, str], int] = {}
    for title, folders in shows.items():
        taken = reserved.get(title, set())
        mains = sorted(
            (
                folder
                for folder, members in folders.items()
                if not _is_special(folder)
                and not _SPINOFF_FOLDER.search(folder)  # a spin-off is its own series
                and not all(_explicit_season(member) is not None for member in members)
            ),
            key=_folder_sort_key,
        )
        number = 0
        for folder in mains:
            number += 1
            while number in taken:
                number += 1
            result[(title, folder)] = number
        for folder in folders:
            if _is_special(folder):
                result[(title, folder)] = 0  # Season 0 = specials / OVAs
    return result


_SPECIAL_FOLDER = re.compile(
    r"\b(ova|oav|oad|special|specials|sp|nced|ncop|movie|film|mozifilm|recap)\b",
    re.IGNORECASE,
)

# A release box may bundle a spin-off — a different show — as a sub-folder
# ("2. Spinoff" next to the season folders). Its files must not pile onto the main
# series' seasons, so such a folder becomes its own series, titled from the files.
_SPINOFF_FOLDER = re.compile(r"\b(spin-?off|gaiden|side\s?stor(?:y|ies))\b", re.IGNORECASE)


def _is_special(folder: str) -> bool:
    return bool(_SPECIAL_FOLDER.search(folder))


def _folder_sort_key(folder: str) -> tuple[int, str]:
    """Order main season folders by an explicit "01." prefix, then name."""
    prefix = re.match(r"^(\d+)", folder)
    return (int(prefix.group(1)) if prefix else 10_000, folder.lower())


def _explicit_season(candidate: _Candidate) -> int | None:
    """A season the file name or an "S01"/"Season N" folder states outright."""
    if candidate.fields.special:
        return None
    if candidate.fields.season is not None:
        return candidate.fields.season
    parts = candidate.path.relative_to(candidate.root).parts
    for folder in reversed(parts[1:-1]):  # sub-folders below the show; nearest first
        match = _SEASON_FOLDER.search(folder)
        if match:
            return int(match.group(1))
    return None


def _season_number(candidate: _Candidate, season_index: dict[tuple[str, str], int]) -> int:
    """Season from the file name, an explicit S01/Season-N folder, else the folder order."""
    if candidate.fields.special:  # a "Show S2 - Special" is still a special, so this wins
        return 0
    explicit = _explicit_season(candidate)
    if explicit is not None:
        return explicit
    parts = candidate.path.relative_to(candidate.root).parts
    if len(parts) >= 3:  # nested in a season folder with no explicit marker
        return season_index.get((candidate.title, parts[1]), 1)
    return 1


_RELEASE_TAIL = re.compile(
    r"\b(bd\s?box|bdbox|bdremux|bdrip|bluray|blu-ray|bd|web-?dl|webrip|hdtv|"
    r"1080p|720p|2160p|x264|x265|hevc|avc|flac|aac|10\s?bit|dual\s?audio)\b.*$",
    re.IGNORECASE,
)
_SEASON_RANGE = re.compile(r"\bS\d{1,2}(\s*-\s*S?\d{1,2})?\b.*$", re.IGNORECASE)
_SEASON_FOLDER = re.compile(r"\bS(?:eason)?\s*0*(\d{1,2})\b", re.IGNORECASE)


def _clean_folder_title(folder: str) -> str:
    """Turn a release folder name into a clean show title for metadata matching."""
    name = folder
    if " " not in name and "." in name:
        # Scene-style folder ("Akame.ga.Kill.1080p.x265"): the dots are the separators.
        # A spaced name keeps its dots — they are part of the title there ("Dr. Stone").
        name = name.replace(".", " ")
    name = re.sub(r"[(\[].*?[)\]]", " ", name)  # drop (...) and [...] groups
    name = _SEASON_RANGE.split(name, maxsplit=1)[0]  # cut at a season marker (S01, S01-S03)
    name = _RELEASE_TAIL.sub("", name)  # drop a trailing release/format tail
    name = re.sub(r"\s+", " ", name).strip(" -_.")
    return name or folder


def _get_or_create_series(session: Session, library: Library, title: str) -> Series:
    existing = session.scalar(
        select(Series).where(Series.library_id == library.id, Series.title == title)
    )
    if existing is not None:
        return existing
    series = Series(library=library, title=title)
    session.add(series)
    session.flush()
    return series


def _get_or_create_season(session: Session, series: Series, number: int) -> Season:
    existing = session.scalar(
        select(Season).where(Season.series_id == series.id, Season.number == number)
    )
    if existing is not None:
        return existing
    season = Season(series=series, number=number)
    session.add(season)
    session.flush()
    return season


def _get_or_create_episode(
    session: Session,
    season: Season,
    number: int,
    title: str | None = None,
    end_number: int | None = None,
) -> Episode:
    existing = session.scalar(
        select(Episode).where(Episode.season_id == season.id, Episode.number == number)
    )
    if existing is not None:
        if existing.title is None and title is not None:
            existing.title = title
        existing.end_number = end_number  # keep the range in sync on re-scan
        return existing
    episode = Episode(season=season, number=number, title=title, end_number=end_number)
    session.add(episode)
    session.flush()
    return episode

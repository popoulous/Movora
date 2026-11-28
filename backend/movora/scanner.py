"""Scan a library's folders, parse file names and populate the media hierarchy.

Idempotent: a media file already indexed (by path) is skipped, so re-scanning a
library only adds what is new.

A library may span several folders (e.g. the same kind of content on two disks). Each
folder is judged on its own: one that can't be reached — or whose walk hit an I/O error —
is left exactly as indexed (nothing pruned, and the shows that have files on it are not
re-numbered either), while the reachable ones are scanned as usual.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from movora.artifacts import (
    has_local_copy,
    release_episode_thumbnail,
    remove_media_file_artifacts,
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
    """
    prober = title_prober or probe_container_title
    parser = parser_for(library.kind)
    roots = _current_roots(session, library)
    walks = [_walk_root(root) for root in roots]
    # Confirm each listing once, before anything is built on it: a share can come off (or
    # be swapped for another mount) while it is walked, and a listing taken across such a
    # change must neither renumber a show nor prune it. This one answer decides all three
    # — what is pruned, what is indexed, and which shows are frozen — so a change can't
    # slip in between a check that freezes and a later one that only skips the prune.
    for walk in walks:
        if walk.healthy and not _listing_still_valid(walk):
            walk.healthy = False
    prunable = [walk.root for walk in walks if walk.healthy]
    failed = [walk.root for walk in walks if not walk.healthy]

    indexed = _library_media_files(session, library.id)
    # A show with files on a folder we can't see right now is frozen for this scan: its
    # season numbering would be worked out from half its folders, and re-mapping on that
    # basis would move (and merge) episodes that are perfectly fine.
    frozen = {
        media_file.episode.season.series_id
        for media_file in indexed
        if root_for(Path(media_file.path), failed) is not None
    }
    # Prune before placing anything, so the slots are judged by what is really left: an
    # episode whose files are all gone (a deleted season) no longer holds its slot against
    # the season moving up into it. Its row stays until the end of the scan, though — a
    # file that was merely renamed lands back on it and keeps its watch progress.
    on_disk = {str(path) for walk in walks if walk.healthy for path in walk.files}
    _prune_missing(session, library.id, roots, prunable, on_disk, data_dir)
    session.expire_all()  # drop the pruned files from the loaded episodes' collections

    by_path = {
        media_file.path: media_file for media_file in _library_media_files(session, library.id)
    }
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

    targets = _plan_targets(candidates, _load_mappings(session, library.id), series_by_title)
    relocated = _relocate_episodes(session, library, targets, by_path)

    total = len(targets)
    new_files: list[MediaFile] = []
    for index, target in enumerate(targets, start=1):
        if on_progress is not None:
            on_progress(index, total)
        path = target.candidate.path
        existing = by_path.get(str(path))
        if existing is not None and existing.episode_id in relocated:
            continue  # moved together with its whole episode above
        series = _get_or_create_series(session, library, target.candidate.title)
        season = _get_or_create_season(session, series, target.season)
        if existing is not None:
            # Re-scan reconciles: move the file if its season/episode mapping changed,
            # keeping the media_file id so the normalized output stays linked. The old
            # episode's title described the old slot (which may keep other files), so a
            # newly created episode takes the file's own container title — probed only
            # when the episode is actually new, to keep re-scans cheap on slow storage.
            episode = session.scalar(
                select(Episode).where(
                    Episode.season_id == season.id, Episode.number == target.number
                )
            )
            if episode is None:
                episode = _get_or_create_episode(
                    session, season, target.number, prober(path), target.end_number
                )
            else:
                episode.end_number = target.end_number  # keep the range in sync on re-scan
            if existing.episode_id != episode.id:
                _migrate_watch_state(session, existing.episode_id, episode.id)
                _migrate_thumbnail(existing, episode)
                existing.episode = episode
            continue
        episode = _get_or_create_episode(
            session, season, target.number, prober(path), target.end_number
        )
        media_file = MediaFile(episode=episode, path=str(path))
        session.add(media_file)
        new_files.append(media_file)
    session.flush()
    prune_empty(session, library.id)
    session.commit()
    return [media_file.id for media_file in new_files]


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
) -> list[_Target]:
    """Pass 1: where every file belongs, worked out before anything is changed."""
    season_index = _season_map(candidates)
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


def _relocate_episodes(
    session: Session,
    library: Library,
    targets: list[_Target],
    by_path: dict[str, MediaFile],
) -> set[int]:
    """Pass 2a: when every file of an episode moves to the same new slot, move the episode
    row itself, so its watch progress, thumbnail and title travel with the content.

    Moving file by file instead would land a file on the episode still sitting at its
    target slot — merging two episodes' progress — whenever a renumbering shifts several
    seasons at once (a new season folder that sorts first). File-level moves remain for
    the cases that need them: an episode that splits, or two different episodes that
    really end up on one slot. Returns the ids of the episodes moved.
    """
    moving: dict[int, list[_Target]] = {}
    episodes: dict[int, Episode] = {}
    for target in targets:
        media_file = by_path.get(str(target.candidate.path))
        if media_file is None:
            continue
        episode = media_file.episode
        if _slot_of(episode) == target.slot:
            continue
        moving.setdefault(episode.id, []).append(target)
        episodes[episode.id] = episode
    plan: dict[int, _Target] = {
        episode_id: items[0]
        for episode_id, items in moving.items()
        if len({item.slot for item in items}) == 1
        and len(items) == len(episodes[episode_id].media_files)
    }
    if not plan:
        return set()
    # Only an episode that still has a file holds its slot. One emptied by the prune (its
    # season was deleted) is on its way out and must not push the season moving into its
    # place back onto file-by-file moves — those would hand it the deleted one's progress.
    occupants: dict[Slot, set[int]] = {}
    vacated: dict[Slot, list[Episode]] = {}
    for episode in session.scalars(
        select(Episode).join(Season).join(Series).where(Series.library_id == library.id)
    ):
        if episode.media_files:
            occupants.setdefault(_slot_of(episode), set()).add(episode.id)
        else:
            vacated.setdefault(_slot_of(episode), []).append(episode)
    # Drop relocations whose target stays taken; repeat, since an episode that no longer
    # moves keeps occupying its own slot, which may be another one's target.
    changed = True
    while changed:
        changed = False
        claims: dict[Slot, int] = {}
        for target in plan.values():
            claims[target.slot] = claims.get(target.slot, 0) + 1
        for episode_id, target in list(plan.items()):
            staying = occupants.get(target.slot, set()) - plan.keys()
            if staying or claims[target.slot] > 1:
                del plan[episode_id]
                changed = True
    for target in plan.values():
        # The emptied episode sitting where this one is going is gone for good: drop it
        # now (with its progress), so the slot never holds two episodes.
        for leftover in vacated.pop(target.slot, []):
            session.delete(leftover)
    session.flush()
    for episode_id, target in plan.items():
        series = _get_or_create_series(session, library, target.candidate.title)
        season = _get_or_create_season(session, series, target.season)
        episode = episodes[episode_id]
        episode.season = season
        episode.number = target.number
        episode.end_number = target.end_number
    session.flush()
    return set(plan)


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


def _prune_missing(
    session: Session,
    library_id: int,
    roots: list[Path],
    prunable: list[Path],
    on_disk: set[str],
    data_dir: Path | None,
) -> None:
    """Drop media files that have vanished from disk (deleted/renamed) so stale entries
    don't linger, then ``prune_empty`` clears the emptied episodes/seasons/series. The
    file's generated artifacts (normalized mp4, device variants, thumbnail, preserved
    assets) are deleted too so nothing is left behind as garbage.

    Safety, per folder: if a folder's storage doesn't answer (or its expected mount is
    gone), the drive is offline rather than every file on it deleted — never wipe its
    entries and their watch history then. Finding nothing on a folder that does answer is
    a different thing: it really was emptied, and its entries have to go, or the last
    deleted file would linger as a card that plays nothing. A file under none of the
    library's folders belonged to a folder taken out of the library, so it goes too.
    Never pruned: a record whose original was sent to the trash on purpose while Movora's
    own playable copy is the only one left.
    """
    for media_file in _library_media_files(session, library_id):
        path = Path(media_file.path)
        root = root_for(path, roots)
        if root is None:
            gone = True
        elif root in prunable:
            gone = media_file.path not in on_disk and not path.is_file()
        else:
            continue
        if not gone or has_local_copy(media_file):
            continue
        if data_dir is not None:
            remove_media_file_artifacts(media_file, data_dir)
        else:
            release_episode_thumbnail(media_file)
        session.delete(media_file)
    session.flush()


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

"""Enrich series with provider metadata (cover, year, score, genres, …), cached on the row.

By default only not-yet-enriched series (external_id is NULL) are fetched, so
re-running is cheap; pass force=True to re-fetch everything.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from movora.db.models import Character, Library, Recommendation, Series
from movora.domain import ParsedFields
from movora.interfaces import MetadataProvider
from movora.season_split import remap_absolute_seasons

ProgressFn = Callable[[int, int], None]  # (done, total)


def enrich_library(
    session: Session,
    library: Library,
    provider: MetadataProvider,
    *,
    force: bool = False,
    on_progress: ProgressFn | None = None,
    extra_languages: tuple[str, ...] = (),
    before_save: Callable[[], None] | None = None,
) -> tuple[int, int]:
    """Fetch metadata for the library's series. By default only not-yet-enriched ones;
    force=True re-fetches all (e.g. after the metadata schema grows). Returns
    (updated, failed) — a provider outage on one series must not abort the rest.

    Per series: everything is fetched first (the match, then its extra languages), with
    nothing written; then the whole result is saved in one short transaction. A network
    failure half-way therefore leaves the series untouched (still unmatched), so the next
    run tries it again — instead of a matched series without its translations that no run
    would ever revisit — and no write lock is held while the provider answers."""
    query = select(Series).where(Series.library_id == library.id)
    if not force:
        query = query.where(Series.external_id.is_(None))
    series_list = list(session.scalars(query))
    total = len(series_list)
    updated = 0
    failed = 0
    for index, series in enumerate(series_list, start=1):
        if on_progress is not None:
            on_progress(index, total)
        try:
            metadata = provider.fetch(ParsedFields(title=series.title))
            if metadata is None:
                continue
            localized = _fetch_localizations(provider, metadata.external_id, extra_languages)
        except httpx.HTTPError:
            failed += 1
            continue
        if before_save is not None:
            before_save()  # e.g. the worker's run check; it may stop the whole run
        series.external_id = metadata.external_id
        series.metadata_provider = metadata.provider
        series.cover_image_url = metadata.cover_image_url
        series.year = metadata.year
        series.banner_image_url = metadata.banner_image_url
        series.description = metadata.description
        series.score = metadata.score
        series.genres = metadata.genres
        series.display_title = metadata.title
        series.native_title = metadata.native_title
        series.format = metadata.format
        series.episode_duration = metadata.episode_duration
        series.end_year = metadata.end_year
        series.recommendations.clear()  # delete-orphan removes the old ones on flush
        series.recommendations.extend(
            Recommendation(
                external_id=rec.external_id,
                title=rec.title,
                cover_image_url=rec.cover_image_url,
                score=rec.score,
                rank=rank,
            )
            for rank, rec in enumerate(metadata.recommendations)
        )
        series.characters.clear()  # delete-orphan removes the old ones on flush
        series.characters.extend(
            Character(
                external_id=char.external_id,
                name=char.name,
                image_url=char.image_url,
                role=char.role,
                rank=rank,
            )
            for rank, char in enumerate(metadata.characters)
        )
        # Split an absolute-numbered box set (e.g. a S01-S02 folder numbered 1-24) into
        # its real seasons using the per-season counts; a no-op for normal layouts.
        if metadata.season_episode_counts:
            remap_absolute_seasons(session, series, metadata.season_episode_counts)
        # Canonical episode titles override the container-derived ones (TMDB only); a
        # multi-episode file (number=1, end_number=3) takes its start episode's title.
        # AniList/Jikan titles come keyed as season 1 + absolute number, so an episode
        # split out to a later season is matched back by its absolute_number.
        titles = {(ep.season_number, ep.number): ep.title for ep in metadata.episodes if ep.title}
        if titles:
            for season in series.seasons:
                for episode in season.episodes:
                    title = titles.get((season.number, episode.number))
                    if title is None and episode.absolute_number is not None:
                        title = titles.get((1, episode.absolute_number))
                    if title is not None:
                        episode.title = title
        _apply_localizations(series, *localized)
        session.commit()  # this series' result, all of it at once
        updated += 1
    session.commit()
    return updated, failed


SeriesI18n = dict[str, dict[str, str | None]]  # lang -> {"title", "description", "genres"}
EpisodeI18n = dict[tuple[int, int], dict[str, str]]  # (season, number) -> {lang: title}


def _fetch_localizations(
    provider: MetadataProvider, external_id: str, languages: tuple[str, ...]
) -> tuple[SeriesI18n, EpisodeI18n]:
    """Fetch the matched title in each extra language (by id, not re-search). Network only:
    nothing is written. The base/match language stays in the plain columns."""
    series_i18n: SeriesI18n = {}
    # (season, number) -> {lang: title}
    episode_i18n: EpisodeI18n = {}
    for lang in languages:
        localization = provider.with_language(lang).localize(external_id)
        if localization is None:
            continue
        series_i18n[lang] = {
            "title": localization.title,
            "description": localization.description,
            "genres": localization.genres,
        }
        for ep in localization.episodes:
            if ep.title:
                episode_i18n.setdefault((ep.season_number, ep.number), {})[lang] = ep.title
    return series_i18n, episode_i18n


def _apply_localizations(
    series: Series, series_i18n: SeriesI18n, episode_i18n: EpisodeI18n
) -> None:
    """Cache the fetched per-language fields on the rows (no I/O)."""
    series.i18n = series_i18n or None
    for season in series.seasons:
        for episode in season.episodes:
            episode.title_i18n = episode_i18n.get((season.number, episode.number)) or None

"""Minimal watch-state: record playback progress and summarise it per series.

Single-user for now — auth wiring is deferred, so everything uses one default local
user (created lazily). Swap current_user() for the authenticated user when auth lands.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from movora.db.models import Episode, Series, User, UserRole, WatchState


def current_user(session: Session) -> User:
    """The active user. Until auth is wired this is one shared local user."""
    user = session.scalar(select(User).order_by(User.id))
    if user is None:
        user = User(username="local", password_hash="", role=UserRole.ADMIN)
        session.add(user)
        session.commit()
    return user


# Reaching the credits IS having watched the episode — nobody sits through them to the
# file's last frame, and no button press should be required for the watched flag.
_CREDITS_TOLERANCE_S = 1.0
_WATCHED_FRACTION = 0.92  # without an outro marker, this far into the runtime counts


def record_watch(
    session: Session,
    user: User,
    episode_id: int,
    *,
    position_seconds: float | None = None,
    watched: bool | None = None,
    duration_seconds: float | None = None,
) -> WatchState:
    """Upsert the watch-state for one episode (position and/or watched flag).

    A position save at/after the episode's outro marker (or ``_WATCHED_FRACTION`` of the
    client-reported runtime when no marker exists) sets the watched flag by itself."""
    state = session.scalar(
        select(WatchState).where(
            WatchState.user_id == user.id, WatchState.episode_id == episode_id
        )
    )
    if state is None:
        state = WatchState(user_id=user.id, episode_id=episode_id)
        session.add(state)
    if position_seconds is not None:
        state.position_seconds = position_seconds
        if watched is None and not state.watched:
            episode = session.get(Episode, episode_id)
            outro = episode.outro_start if episode is not None else None
            reached_credits = (
                outro is not None and position_seconds >= outro - _CREDITS_TOLERANCE_S
            )
            # The runtime fraction stands in for a missing marker only: with the credits'
            # start known, 92% of a long episode can still be well before them.
            reached_fraction = (
                outro is None
                and duration_seconds is not None
                and duration_seconds > 0
                and position_seconds >= duration_seconds * _WATCHED_FRACTION
            )
            if reached_credits or reached_fraction:
                state.watched = True
    if watched is not None:
        state.watched = watched
    session.commit()
    return state


def resume_position(session: Session, user: User, episode_id: int) -> float:
    """Saved position to seek back to (0 if none, or the episode is finished)."""
    state = session.scalar(
        select(WatchState).where(
            WatchState.user_id == user.id, WatchState.episode_id == episode_id
        )
    )
    if state is None or state.watched:
        return 0.0
    return state.position_seconds


def pick_continue_episode(
    ordered: list[Episode], states: dict[int, WatchState]
) -> Episode | None:
    """The episode to resume: the most recently-updated unfinished episode that has saved
    progress, else the first not-yet-watched one (None when every episode is watched). This
    resumes where the viewer actually left off even if they jumped ahead out of order."""
    in_progress = [ep for ep in ordered if ep.id in states and not states[ep.id].watched]
    if in_progress:
        return max(in_progress, key=lambda ep: states[ep.id].updated_at)
    return next((ep for ep in ordered if not (ep.id in states and states[ep.id].watched)), None)


def watched_episode_ids(session: Session, user: User, episode_ids: list[int]) -> set[int]:
    if not episode_ids:
        return set()
    return set(
        session.scalars(
            select(WatchState.episode_id).where(
                WatchState.user_id == user.id,
                WatchState.episode_id.in_(episode_ids),
                WatchState.watched.is_(True),
            )
        )
    )


@dataclass
class WatchSummary:
    status: str  # not_started | watching | completed
    episodes_watched: int
    total: int
    percent: int
    continue_episode_id: int | None
    started_at: datetime | None
    finished_at: datetime | None


def series_watch_summary(session: Session, user: User, series: Series) -> WatchSummary:
    episodes = [
        episode
        # Season 0 (specials) sorts after the numbered seasons so "continue" follows the
        # main run, not an OVA.
        for season in sorted(series.seasons, key=lambda s: (s.number == 0, s.number))
        for episode in sorted(season.episodes, key=lambda e: e.number)
    ]
    total = len(episodes)
    episode_ids = [episode.id for episode in episodes]
    states = {
        state.episode_id: state
        for state in session.scalars(
            select(WatchState).where(
                WatchState.user_id == user.id, WatchState.episode_id.in_(episode_ids)
            )
        )
    } if episode_ids else {}

    episodes_watched = sum(1 for state in states.values() if state.watched)
    percent = round(episodes_watched * 100 / total) if total else 0
    continue_ep = pick_continue_episode(episodes, states)
    continue_id = continue_ep.id if continue_ep is not None else None
    times = [state.updated_at for state in states.values()]
    started_at = min(times) if times else None
    finished_at = max(times) if total and episodes_watched >= total else None
    if not states:  # any saved progress counts as "watching", matching the library cards
        status = "not_started"
    elif total > 0 and episodes_watched >= total:
        status = "completed"
    else:
        status = "watching"
    return WatchSummary(
        status=status,
        episodes_watched=episodes_watched,
        total=total,
        percent=percent,
        continue_episode_id=continue_id,
        started_at=started_at,
        finished_at=finished_at,
    )

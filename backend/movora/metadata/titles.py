"""Shared title heuristics for the anime metadata providers."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from difflib import SequenceMatcher
from typing import TypeVar


def collapse_leading_particle(title: str) -> str:
    # Fansubs often split a leading particle that the databases write as one word
    # ("To Aru" -> "Toaru", "Re Zero" -> "ReZero"); joining it lets the search match.
    return re.sub(r"\b([A-Za-z]{2,3})\s+([A-Za-z])", r"\1\2", title, count=1)


_SEASON_MARKER = re.compile(
    r"""
      \b(?:season|series|part|cour)\s*(?:\d+|[ivx]+)\b  # "Season II", "Part 2"
    | \b\d+(?:st|nd|rd|th)\s+(?:season|cour)\b          # "2nd Season"
    | \bs\d+\b                                          # "S2"
    | \s[ivx]{2,}$                                      # a trailing numeral: "Danmachi II"
    """,
    re.IGNORECASE | re.VERBOSE,
)


def has_season_marker(title: str) -> bool:
    """Whether a title names a particular season rather than the show as a whole.

    Anime is released one box per season and marks the later ones in the name, so the
    absence of a marker is itself a statement: this is the show from the beginning. Only
    explicit markers count — a bare trailing number is too often part of the real title
    ("Psycho-Pass 3" is a season, "Fate/Zero" is not) to read either way.
    """
    return _SEASON_MARKER.search(title) is not None


# How close a name has to come before it counts as the show we asked about. Measured
# against the whole library: every title matches its entry outright or as a prefix, and
# the nearest wrong answer seen (TMDB offering the spin-off for the parent show) scores
# around 0.1 — so the gap this sits in is wide, not a tuned edge.
MATCH_THRESHOLD = 0.85
_EXACT = 1.0
_CONTAINED = 0.9
_PUNCTUATION = re.compile(r"[^a-z0-9]+")

_T = TypeVar("_T")


def _normalise(value: str) -> str:
    return _PUNCTUATION.sub(" ", value.lower()).strip()


def _holds(haystack: str, needle: str) -> bool:
    """Whether ``haystack`` says ``needle`` as a whole run of words — "railgun" is in
    "toaru kagaku no railgun", but "gar" is not in "grimgar"."""
    return f" {needle} " in f" {haystack} "


def match_score(query: str, names: Iterable[str | None]) -> float:
    """How well the best of a candidate's names answers ``query``, from 0.0 to 1.0.

    A search engine hands back its best guess whether or not the guess is any good, so
    the name is the only thing that separates an answer from a shrug. Every name a
    candidate carries is fair game, synonyms included: releases are named by abbreviation
    ("Danmachi") far more often than by the official romanisation.

    One name containing the other counts, because a release folder shortens long titles
    from either end — "Railgun" for "Toaru Kagaku no Railgun". An exact name still
    outranks a containing one, and that ordering is what keeps a show ahead of its own
    spin-off: the parent's name *is* "Danmachi", the spin-off's merely contains it.
    """
    wanted = _normalise(query)
    if not wanted:
        return 0.0
    best = 0.0
    for name in names:
        candidate = _normalise(name) if name else ""
        if not candidate:
            continue
        if candidate == wanted:
            return _EXACT
        if _holds(candidate, wanted) or _holds(wanted, candidate):
            best = max(best, _CONTAINED)
            continue
        best = max(best, SequenceMatcher(None, wanted, candidate).ratio())
    return best


def best_match(
    query: str, candidates: Iterable[_T], names: Callable[[_T], Iterable[str | None]]
) -> _T | None:
    """The candidate that answers ``query`` best, or None when none of them do.

    None is a real result and better than the alternative: a wrong show wears the right
    show's poster until someone notices, while nothing at all is asked again next time.
    """
    best: _T | None = None
    best_score = 0.0
    for candidate in candidates:
        score = match_score(query, names(candidate))
        if score > best_score:
            best, best_score = candidate, score
    return best if best_score >= MATCH_THRESHOLD else None

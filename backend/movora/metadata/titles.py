"""Shared title heuristics for the anime metadata providers."""

from __future__ import annotations

import re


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

"""Absolute episode numbers resolved onto a metadata provider's season layout.

The layout is *data*, never a live lookup: the pipeline has no network access and
a rerun has to be deterministic, so a mapped show is a snapshot in
``plugins/anime_seasons.json`` that records the provider id and the date it was
taken. A show without an entry keeps the single-season layout.

An entry stores ``(season, episode_count)`` because the seasons of a
long-running show partition the absolute numbering: One Piece's seasons 1-16 hold
692 episodes, so absolute 700 belongs to season 17. Whether the file name keeps
the absolute number or restarts at 1 inside the season is the entry's ``mode``,
because providers disagree: TMDB numbers One Piece 693-748 inside season 17, but
numbers a show built out of separate series 1-47 inside each season.

An entry may also store the provider's season title as a third element,
``(season, episode_count, title)``. The pipeline renders it into the season's
``season.nfo`` together with the true episode range derived from the counts —
TMDB's own prose overviews state arc ranges that contradict its counts, so the
range always comes from the numbers, never from the prose. An entry without a
title falls back to ``Stagione N``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

#: ``absolute`` keeps the provider's global episode number in the file name
#: (season 17 of One Piece holds 693-748, so the file is ``S17E700``).
#: ``per_season`` restarts at 1 inside every season (``S02E16``).
MODES = frozenset({"absolute", "per_season"})


class SeasonMapError(ValueError):
    """``anime_seasons.json`` is unreadable or self-contradictory."""


@dataclass(frozen=True, slots=True)
class SeasonSpan:
    season: int
    count: int
    title: str | None = None


@dataclass(frozen=True, slots=True)
class ShowSeasons:
    """One show's season layout, as a snapshot of its metadata provider."""

    title: str
    year: int | None
    mode: str
    seasons: tuple[SeasonSpan, ...]

    @property
    def episode_count(self) -> int:
        """Last absolute episode number the map covers."""
        return sum(span.count for span in self.seasons)

    def span(self, season: int) -> SeasonSpan | None:
        """The map entry for one season, or ``None`` when it is not mapped."""
        for entry in self.seasons:
            if entry.season == season:
                return entry
        return None

    def season_range(self, season: int) -> tuple[int, int, int] | None:
        """``(first, last, count)`` absolute numbers owned by one season."""
        first = 1
        for entry in self.seasons:
            last = first + entry.count - 1
            if entry.season == season:
                return first, last, entry.count
            first = last + 1
        return None

    def season_title(self, season: int) -> str | None:
        """The stored provider title, or ``None`` when the entry has none."""
        entry = self.span(season)
        if entry is None or entry.title is None or not entry.title.strip():
            return None
        return entry.title.strip()

    def resolve(self, absolute: int) -> tuple[int, int] | None:
        """``700`` → ``(17, 700)``; ``None`` when no season claims that number."""
        if absolute < 1:
            return None
        offset = 0
        for span in self.seasons:
            if offset < absolute <= offset + span.count:
                episode = absolute if self.mode == "absolute" else absolute - offset
                return span.season, episode
            offset += span.count
        return None


def _int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse(document: object, *, source: str = "<map>") -> tuple[ShowSeasons, ...]:
    """Validate a map document. Unknown top-level keys are ignored."""
    if not isinstance(document, dict):
        raise SeasonMapError(f"{source}: expected an object at the top level")
    shows = document.get("shows")
    if not isinstance(shows, list):
        raise SeasonMapError(f"{source}: 'shows' must be a list")
    entries: list[ShowSeasons] = []
    seen: set[tuple[str, int | None]] = set()
    for index, raw in enumerate(shows):
        entries.append(_entry(raw, f"{source}: shows[{index}]", seen))
    return tuple(entries)


def _entry(raw: object, where: str, seen: set[tuple[str, int | None]]) -> ShowSeasons:
    if not isinstance(raw, dict):
        raise SeasonMapError(f"{where}: expected an object")
    title = raw.get("title")
    if not isinstance(title, str) or not title.strip():
        raise SeasonMapError(f"{where}: 'title' must be a non-empty string")
    year = raw.get("year")
    if year is not None and not _int(year):
        raise SeasonMapError(f"{where}: 'year' must be an integer or null")
    mode = raw.get("mode")
    if mode not in MODES:
        raise SeasonMapError(f"{where}: 'mode' must be one of {sorted(MODES)}")
    spans = _spans(raw.get("seasons"), where)
    key = (" ".join(title.split()).casefold(), year)
    if key in seen:
        raise SeasonMapError(f"{where}: {title.strip()!r} ({year}) is listed twice")
    seen.add(key)
    return ShowSeasons(title=title.strip(), year=year, mode=mode, seasons=spans)


def _spans(raw: object, where: str) -> tuple[SeasonSpan, ...]:
    if not isinstance(raw, list) or not raw:
        raise SeasonMapError(f"{where}: 'seasons' must be a non-empty list")
    spans: list[SeasonSpan] = []
    seen: set[int] = set()
    for position, pair in enumerate(raw):
        spot = f"{where}: seasons[{position}]"
        if (
            not isinstance(pair, list)
            or len(pair) not in (2, 3)
            or not all(_int(v) for v in pair[:2])
        ):
            raise SeasonMapError(f"{spot} must be [season, episode_count] integers")
        season, count = pair[0], pair[1]
        title: str | None = None
        if len(pair) == 3:
            if not isinstance(pair[2], str):
                raise SeasonMapError(f"{spot}: the season title must be a string")
            title = pair[2].strip() or None
        if season < 1:
            raise SeasonMapError(f"{spot}: season {season} < 1; specials are never mapped")
        if count < 1:
            raise SeasonMapError(f"{spot}: season {season} holds {count} episodes")
        if season in seen:
            raise SeasonMapError(f"{spot}: season {season} is listed twice")
        if spans and season <= spans[-1].season:
            fallback = spans[-1].season
            raise SeasonMapError(f"{spot}: seasons must ascend; {season} follows {fallback}")
        seen.add(season)
        spans.append(SeasonSpan(season=season, count=count, title=title))
    return tuple(spans)


def place(show: ShowSeasons | None, absolute: int) -> tuple[int, int]:
    """Season and episode for one absolute number; flat ``Season 01`` when unmapped.

    An absolute number past the snapshot is not an error: the map is taken on a
    date, the downloader keeps going, and a flat entry is still better than
    dropping the episode.
    """
    if show is None:
        return 1, absolute
    resolved = show.resolve(absolute)
    if resolved is not None:
        return resolved
    logger.warning(
        "%s: episode %d is past the season map, which covers 1-%d; keeping it in Season 01",
        show.title,
        absolute,
        show.episode_count,
    )
    return 1, absolute


def overview_text(season: int, title: str | None, first: int, last: int, count: int) -> str:
    """One season's ``season.nfo`` overview: provider title plus true range.

    The range always comes from the episode counts, because TMDB's prose
    overviews state arc ranges that contradict its own counts (One Piece S3
    prose says 78-92 for 14 episodes, which is 78-91). A season without a
    stored title falls back to ``Stagione N``.
    """
    name = title.strip() if title and title.strip() else f"Stagione {season}"
    episodes = "1 episodio" if count == 1 else f"{count} episodi"
    return f"{name}. Episodi dal {first} al {last} ({episodes})."


def season_overview(show: ShowSeasons, season: int) -> str | None:
    """The overview for a mapped season, or ``None`` when it is not mapped."""
    span_range = show.season_range(season)
    if span_range is None:
        return None
    first, last, count = span_range
    return overview_text(season, show.season_title(season), first, last, count)


def observed_overview(season: int, numbers: tuple[int, ...] | list[int]) -> str | None:
    """The overview for a season the map does not know, from files on disk.

    A flat or provider-split season has no snapshot, so its range is the
    smallest to the largest absolute number actually present.
    """
    ordered = sorted(numbers)
    if not ordered:
        return None
    return overview_text(season, None, ordered[0], ordered[-1], len(ordered))


def find(
    entries: tuple[ShowSeasons, ...], title: str, year: int | None
) -> ShowSeasons | None:
    """The entry for a show, ignoring ``(ITA)``-style noise and case.

    An entry with a year only rejects a show whose year is known and different,
    so ``One Piece (2023)`` never inherits the 1999 map.
    """
    wanted = " ".join(title.split()).casefold()
    for entry in entries:
        if " ".join(entry.title.split()).casefold() != wanted:
            continue
        if entry.year is not None and year is not None and entry.year != year:
            continue
        return entry
    return None


def load(path: Path) -> tuple[ShowSeasons, ...]:
    """Read a map file. A missing file simply means "nothing is mapped"."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ()
    except OSError as exc:
        raise SeasonMapError(f"{path}: {exc}") from exc
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise SeasonMapError(f"{path}: not valid JSON ({exc})") from exc
    return parse(document, source=path.name)


__all__ = [
    "MODES",
    "SeasonMapError",
    "SeasonSpan",
    "ShowSeasons",
    "find",
    "load",
    "observed_overview",
    "overview_text",
    "parse",
    "place",
    "season_overview",
]

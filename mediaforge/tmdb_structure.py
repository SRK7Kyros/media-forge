"""TMDB's season list for one show - the *shape* of a library tile.

A derived layout must never invent a season.  TMDB owns how many seasons a show
has and how many episodes each holds; this module reads exactly that, and the
derivation only ever answers "which folder belongs here, and where does its first
episode fall".  So a chain of six MAL releases can fill four TMDB seasons, and a
release whose episode count would run past the last listed episode is a reported
placement failure rather than a fifth season.

Episode order is the library's order - season, then episode number - never the
air-date order, because :meth:`mediaforge.naming.derived.DerivedRecord.place`
walks the season list positionally.  Air dates are used to *find* a release's
window and to check that it is contiguous and forward in time.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .anime_map import FixtureError, tmdb_api_key, tmdb_get

logger = logging.getLogger(__name__)

#: Identity is resolved from MAL's English titles, so the search is English too.
LANGUAGE = "en-US"
#: A sequel's title is searched through its whole MAL chain, so the hit list is
#: read whole: TMDB ranks ``"Dragon Ball"`` seventh behind its own sequels.
SEARCH_HITS = 20
PAUSE_SECONDS = 0.05
#: Bumped when a cached structure gains a field an older file cannot answer
#: (version 2 added season 0); a mismatch is a refetch, never a silent default.
CACHE_VERSION = 2


class TmdbError(RuntimeError):
    """TMDB could not answer, or its season list contradicts itself."""


@dataclass(frozen=True, slots=True)
class Episode:
    season: int
    number: int
    air: date | None
    title: str | None = None
    plot: str | None = None
    runtime: int | None = None
    tmdb: int | None = None
    #: TheTVDB's id for this episode at its own coordinate, filled only for an
    #: episode a layout appends (the measured snapshot supplies it).
    tvdb: int | None = None

    @property
    def label(self) -> str:
        return f"S{self.season:02d}E{self.number:02d}"


@dataclass(frozen=True, slots=True)
class Show:
    """One TMDB series, flattened: its seasons and every episode in season order."""

    id: int
    name: str
    first_air: date | None
    episodes: tuple[Episode, ...]
    #: Season 0 as TMDB states it.  It never places a folder, but a main-chain
    #: special the layout appends to a real season takes its title, plot, air
    #: date, runtime and provider id from here.
    specials: tuple[Episode, ...] = ()

    @property
    def seasons(self) -> tuple[tuple[int, int], ...]:
        """``[season, episode_count]`` ascending, season 0 excluded (a derived
        record places ordinary episodes only)."""
        counts: list[tuple[int, int]] = []
        for episode in self.episodes:
            if counts and counts[-1][0] == episode.season:
                counts[-1] = (episode.season, counts[-1][1] + 1)
            else:
                counts.append((episode.season, 1))
        return tuple(counts)

    @property
    def total(self) -> int:
        return len(self.episodes)

    def window(self, start: int, count: int) -> tuple[Episode, ...]:
        return self.episodes[start : start + count]


@dataclass(frozen=True, slots=True)
class Hit:
    id: int
    name: str
    first_air: date | None


@dataclass(frozen=True, slots=True)
class Film:
    """One TMDB movie hit: an id, the two titles a folder may name it by, its date."""

    id: int
    title: str
    original_title: str
    released: date | None


def parse_films(body: object) -> tuple[Film, ...]:
    """Validate a ``/search/movie`` answer into :class:`Film` candidates."""
    results = body.get("results") if isinstance(body, dict) else None
    films: list[Film] = []
    for row in results or []:
        if not isinstance(row, dict) or not isinstance(row.get("id"), int):
            continue
        title = _text(row.get("title")) or ""
        original = _text(row.get("original_title")) or title
        films.append(Film(row["id"], title, original, _day(row.get("release_date"))))
    return tuple(films[:SEARCH_HITS])


def _day(value: object) -> date | None:
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_show(body: object, seasons: object, *, show_id: int) -> Show:
    """Build a :class:`Show` from ``/tv/{id}`` plus one payload per season."""
    if not isinstance(body, dict):
        raise TmdbError(f"tv/{show_id}: expected an object")
    name = body.get("name")
    if not isinstance(name, str) or not name.strip():
        raise TmdbError(f"tv/{show_id}: no name")
    listed: dict[int, int] = {}
    for row in body.get("seasons") or []:
        if not isinstance(row, dict):
            continue
        number, count = row.get("season_number"), row.get("episode_count")
        if isinstance(number, int) and number >= 1 and isinstance(count, int):
            listed[number] = count
    if not listed:
        raise TmdbError(f"tv/{show_id}: the show lists no ordinary season")
    if not isinstance(seasons, dict):
        raise TmdbError(f"tv/{show_id}: season payloads must be a mapping")
    episodes: list[Episode] = []
    for number in sorted(listed):
        payload = seasons.get(number)
        if not isinstance(payload, dict):
            missing = f"tv/{show_id}: no payload for season {number}"
            raise TmdbError(missing)
        rows = [row for row in payload.get("episodes") or [] if isinstance(row, dict)]
        numbered = [row for row in rows if isinstance(row.get("episode_number"), int)]
        if len(numbered) != listed[number]:
            raise TmdbError(
                f"tv/{show_id}: season {number} lists {listed[number]} episodes "
                f"and answers {len(numbered)}"
            )
        for row in sorted(numbered, key=lambda item: item["episode_number"]):
            episodes.append(
                Episode(season=number, number=row["episode_number"], air=_day(row.get("air_date")))
            )
    return Show(
        id=show_id,
        name=name.strip(),
        first_air=_day(body.get("first_air_date")),
        episodes=tuple(episodes),
        specials=_specials(seasons.get(0), show_id=show_id),
    )


def _specials(payload: object, *, show_id: int) -> tuple[Episode, ...]:
    """Season 0 with the prose an appended episode's NFO needs.

    TMDB occasionally publishes fewer rows than the show's own ``episode_count``
    for season 0 (specials are added and retired continuously), so the count is
    not enforced the way an ordinary season's is: a row that is there is read,
    and a missing row only costs one candidate its metadata.
    """
    if not isinstance(payload, dict):
        return ()
    rows = [row for row in payload.get("episodes") or [] if isinstance(row, dict)]
    numbered = [row for row in rows if isinstance(row.get("episode_number"), int)]
    return tuple(
        Episode(
            season=0,
            number=row["episode_number"],
            air=_day(row.get("air_date")),
            title=_text(row.get("name")),
            plot=_text(row.get("overview")),
            runtime=row.get("runtime") if isinstance(row.get("runtime"), int) else None,
            tmdb=row.get("id") if isinstance(row.get("id"), int) else None,
        )
        for row in sorted(numbered, key=lambda item: item["episode_number"])
    )


def _text(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _slug(path: str, params: dict[str, str] | None) -> str:
    query = "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()))
    raw = f"{path}?{query}" if query else path
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", raw)[:140]


class Source:
    """A cache-first TMDB reader: search by title, then one show's structure."""

    def __init__(
        self,
        *,
        api_key: str,
        cache: Path,
        refresh: bool = False,
        offline: bool = False,
        language: str = LANGUAGE,
        pause: float = PAUSE_SECONDS,
        sleep: object | None = None,
    ) -> None:
        self._key = api_key
        self._cache = cache
        self._refresh = refresh
        self._offline = offline
        self._language = language
        self._pause = pause
        self._sleep = sleep or time.sleep
        self.requests = 0
        self.cached = 0

    def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        spot = self._cache / (_slug(path, params) + ".json")
        if spot.exists() and not self._refresh:
            try:
                self.cached += 1
                return json.loads(spot.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                logger.warning("tmdb cache %s unreadable (%s); refetching", spot, exc)
        if self._offline:
            raise TmdbError(
                f"{path}: not in the cache and offline mode is on ({spot}); "
                f"fetch it once without --offline"
            )
        self.requests += 1
        body = tmdb_get(self._key, path, params=params, language=self._language)
        self._sleep(self._pause)
        try:
            spot.parent.mkdir(parents=True, exist_ok=True)
            spot.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            logger.warning("tmdb cache %s not written: %s", spot, exc)
        return body

    def search(self, title: str) -> tuple[Hit, ...]:
        """TV candidates for a title, in TMDB's own relevance order."""
        try:
            body = self._get("/search/tv", {"query": title})
        except FixtureError as exc:
            raise TmdbError(str(exc)) from exc
        hits: list[Hit] = []
        for row in (body.get("results") if isinstance(body, dict) else None) or []:
            if not isinstance(row, dict) or not isinstance(row.get("id"), int):
                continue
            hits.append(
                Hit(
                    id=row["id"],
                    name=row.get("name") if isinstance(row.get("name"), str) else "",
                    first_air=_day(row.get("first_air_date")),
                )
            )
        return tuple(hits[:SEARCH_HITS])

    def films(self, title: str, year: int | None = None) -> tuple[Film, ...]:
        """Movie candidates for a title, narrowed to one release year when stated."""
        params = {"query": title}
        if year is not None:
            params["year"] = str(year)
        try:
            body = self._get("/search/movie", params)
        except FixtureError as exc:
            raise TmdbError(str(exc)) from exc
        return parse_films(body)

    def show(self, show_id: int) -> Show:
        """The show plus one payload per season, cached as a structure.

        Season 0 is read too, and only for the prose: it never places a folder,
        but a main-chain special the layout appends to a real season is named from
        the special's own TMDB entry, and that entry only exists there.
        """
        spot = self._cache / (_slug(f"/structure/{show_id}", None) + ".json")
        if spot.exists() and not self._refresh:
            try:
                self.cached += 1
                return _from_json(json.loads(spot.read_text(encoding="utf-8")), show_id)
            except (OSError, ValueError, TmdbError) as exc:
                logger.warning("tmdb structure %s unreadable (%s); refetching", spot, exc)
        try:
            body = self._get(f"/tv/{show_id}")
            listed = [
                row["season_number"]
                for row in body.get("seasons") or []
                if isinstance(row, dict)
                and isinstance(row.get("season_number"), int)
                and row["season_number"] >= 1
                and row.get("episode_count")
            ]
            seasons = {number: self._get(f"/tv/{show_id}/season/{number}") for number in listed}
            if any(
                isinstance(row, dict)
                and row.get("season_number") == 0
                and row.get("episode_count")
                for row in body.get("seasons") or []
            ):
                seasons[0] = self._specials(show_id)
        except FixtureError as exc:
            raise TmdbError(str(exc)) from exc
        show = parse_show(body, seasons, show_id=show_id)
        try:
            spot.parent.mkdir(parents=True, exist_ok=True)
            spot.write_text(json.dumps(_to_json(show), ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            logger.warning("tmdb structure %s not written: %s", spot, exc)
        return show

    def _specials(self, show_id: int) -> object:
        """Season 0, or an empty payload when TMDB has no such season to answer."""
        try:
            return self._get(f"/tv/{show_id}/season/0")
        except FixtureError as exc:
            logger.info("tmdb tv/%s has no season 0 (%s)", show_id, exc)
            return {}


def _to_json(show: Show) -> dict[str, Any]:
    return {
        "version": CACHE_VERSION,
        "id": show.id,
        "name": show.name,
        "first_air": show.first_air.isoformat() if show.first_air else None,
        "episodes": [
            [episode.season, episode.number, episode.air.isoformat() if episode.air else None]
            for episode in show.episodes
        ],
        "specials": [
            [
                episode.number,
                episode.air.isoformat() if episode.air else None,
                episode.title,
                episode.plot,
                episode.runtime,
                episode.tmdb,
            ]
            for episode in show.specials
        ],
    }


def _from_json(document: Any, show_id: int) -> Show:
    if not isinstance(document, dict) or document.get("id") != show_id:
        raise TmdbError(f"tv/{show_id}: cached structure names another show")
    if document.get("version") != CACHE_VERSION:
        raise TmdbError(f"tv/{show_id}: cached structure predates season 0")
    rows = document.get("episodes")
    if not isinstance(rows, list) or not rows:
        raise TmdbError(f"tv/{show_id}: cached structure holds no episode")
    episodes: list[Episode] = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 3:
            raise TmdbError(f"tv/{show_id}: malformed cached episode")
        season, number, air = row
        if not isinstance(season, int) or not isinstance(number, int):
            raise TmdbError(f"tv/{show_id}: malformed cached episode")
        episodes.append(Episode(season=season, number=number, air=_day(air)))
    specials: list[Episode] = []
    for row in document.get("specials") or []:
        if not isinstance(row, list) or len(row) != 6 or not isinstance(row[0], int):
            raise TmdbError(f"tv/{show_id}: malformed cached special")
        number, air, title, plot, runtime, tmdb = row
        specials.append(
            Episode(
                season=0,
                number=number,
                air=_day(air),
                title=title if isinstance(title, str) else None,
                plot=plot if isinstance(plot, str) else None,
                runtime=runtime if isinstance(runtime, int) else None,
                tmdb=tmdb if isinstance(tmdb, int) else None,
            )
        )
    return Show(
        id=show_id,
        name=str(document.get("name") or ""),
        first_air=_day(document.get("first_air")),
        episodes=tuple(episodes),
        specials=tuple(specials),
    )


def client(
    repo: Path, *, cache: Path, refresh: bool = False, offline: bool = False
) -> Source:
    """A reader for this checkout's key and cache directory."""
    key = tmdb_api_key(repo)
    if not key:
        raise TmdbError("MF_TMDB_API_KEY is empty")
    return Source(api_key=key, cache=cache, refresh=refresh, offline=offline)


__all__ = [
    "Episode",
    "Film",
    "Hit",
    "Show",
    "Source",
    "TmdbError",
    "client",
    "parse_films",
    "parse_show",
]

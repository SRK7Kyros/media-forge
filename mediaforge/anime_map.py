"""Regenerate ``plugins/anime_seasons.json`` from a committed TMDB snapshot.

The season map the pipeline reads is a generated artifact: the raw input is
the trimmed TMDB fixture (``tv/37854`` plus one payload per season, it-IT),
and this module projects it onto the ``[season, count, title]`` rows the
runtime parses. The pipeline itself never touches the network; the fixture is
refreshed deliberately, via ``mediaforge anime-seasons --refresh``.

Two facts make the projection exact rather than heuristic:

* TMDB numbers One Piece's season episodes with the *absolute* episode number
  (season 2 starts at 62, season 13 runs 422-522), so the counts and the
  season boundaries both fall out of the episode lists.
* the it-IT season payloads carry the saga titles verbatim, including season
  23, which TMDB it-IT names ``Stagione 23``.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import fsutil
from .config import merged_env

FIXTURE_NAME = "tmdb_one_piece.json"
MAP_NAME = "anime_seasons.json"
MAP_VERSION = 1
MAP_MODE = "absolute"  # the fixture covers the absolute-numbered One Piece run
TMDB_SHOW_ID = 37854
TMDB_LANGUAGE = "it-IT"
OFFLINE_SWITCH = "MF_OFFLINE"
KEY_NAME = "MF_TMDB_API_KEY"

NOTE = (
    "Generated from tests/fixtures/tmdb_one_piece.json by "
    "`mediaforge anime-seasons`; do not edit by hand. Seasons are cumulative "
    "[season, episode_count] in ascending order, specials (season 0) excluded, "
    "so absolute 700 falls in the season that owns 693-748. Each season may "
    "carry the provider's season title as a third element; without one the "
    "overview falls back to 'Stagione N'. Titles are the TMDB it-IT season "
    "names verbatim as of the fetched date. TMDB's prose overviews contradict "
    "its own counts on S3/S13/S14/S15, so season.nfo states the range derived "
    "from these counts. The 23-season split is fan-maintained, not "
    "arc-canonical (TMDB's own Wikipedia Seasons group counts Drum 15, "
    "Alabasta 38 and Zou 36 against 14, 39 and 55 here)."
)


class FixtureError(ValueError):
    """The TMDB fixture is unreadable or self-contradictory."""


@dataclass(frozen=True, slots=True)
class SeasonSnapshot:
    season: int
    name: str | None
    episodes: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Fixture:
    fetched: str
    language: str
    show_id: int
    show_name: str
    show_year: int
    number_of_episodes: int
    tmdb_counts: dict[int, int]
    seasons: tuple[SeasonSnapshot, ...]


def default_fixture_path(repo: Path) -> Path:
    return repo / "tests" / "fixtures" / FIXTURE_NAME


def default_map_path(repo: Path) -> Path:
    return repo / "plugins" / MAP_NAME


def tmdb_api_key(repo: Path) -> str:
    """``MF_TMDB_API_KEY`` from ``.env``, exactly the way config reads it.

    The process environment wins over the file, so a shell export overrides
    the checkout's key without touching it.
    """
    return merged_env(repo).get(KEY_NAME, "").strip()


def is_offline(repo: Path) -> bool:
    """``MF_OFFLINE`` says the network is out of bounds; refresh stays home."""
    return merged_env(repo).get(OFFLINE_SWITCH, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _require(mapping: Mapping[str, Any], key: str, where: str) -> Any:
    if not isinstance(mapping, Mapping) or key not in mapping:
        raise FixtureError(f"{where}: missing {key!r}")
    return mapping[key]


def load_fixture(path: Path) -> Fixture:
    """Read and validate a fixture file; the map build trusts this shape."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FixtureError(f"{path}: {exc}") from exc
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise FixtureError(f"{path}: not valid JSON ({exc})") from exc
    return parse_fixture(document, source=str(path))


def parse_fixture(document: Any, *, source: str = "<fixture>") -> Fixture:
    show = _require(document, "show", source)
    if not isinstance(show, Mapping):
        raise FixtureError(f"{source}: 'show' must be an object")
    first_air_date = _require(show, "first_air_date", f"{source}: show")
    if not isinstance(first_air_date, str) or len(first_air_date) < 4:
        raise FixtureError(f"{source}: show 'first_air_date' is not a date")
    try:
        year = int(first_air_date.split("-")[0])
    except ValueError as exc:
        raise FixtureError(
            f"{source}: show 'first_air_date' is not a date: {first_air_date!r}"
        ) from exc
    tmdb_counts: dict[int, int] = {}
    for row in show.get("tmdb_seasons", []):
        if not isinstance(row, Mapping):
            raise FixtureError(f"{source}: 'tmdb_seasons' rows must be objects")
        number, count = row.get("season_number"), row.get("episode_count")
        if not isinstance(number, int) or not isinstance(count, int):
            raise FixtureError(f"{source}: 'tmdb_seasons' rows need integer numbers")
        tmdb_counts[number] = count
    raw_seasons = _require(document, "seasons", source)
    if not isinstance(raw_seasons, list) or not raw_seasons:
        raise FixtureError(f"{source}: 'seasons' must be a non-empty list")
    seasons: list[SeasonSnapshot] = []
    for position, raw in enumerate(raw_seasons):
        where = f"{source}: seasons[{position}]"
        if not isinstance(raw, Mapping):
            raise FixtureError(f"{where}: expected an object")
        number = raw.get("season_number")
        episodes = raw.get("episode_numbers")
        if not isinstance(number, int) or number < 1:
            raise FixtureError(f"{where}: 'season_number' must be a season (>= 1)")
        if (
            not isinstance(episodes, list)
            or not episodes
            or any(not isinstance(e, int) or isinstance(e, bool) for e in episodes)
        ):
            raise FixtureError(f"{where}: 'episode_numbers' must be integers")
        name = raw.get("name")
        if name is not None and not isinstance(name, str):
            raise FixtureError(f"{where}: 'name' must be a string or absent")
        seasons.append(
            SeasonSnapshot(season=number, name=name, episodes=tuple(episodes))
        )
    seasons.sort(key=lambda snapshot: snapshot.season)
    fetched = document.get("fetched")
    if not isinstance(fetched, str) or not fetched.strip():
        raise FixtureError(f"{source}: 'fetched' must be a date string")
    language = document.get("language")
    if not isinstance(language, str) or not language.strip():
        raise FixtureError(f"{source}: 'language' must be a string")
    number_of_episodes = show.get("number_of_episodes")
    if not isinstance(number_of_episodes, int):
        raise FixtureError(f"{source}: show 'number_of_episodes' must be an integer")
    return Fixture(
        fetched=fetched.strip(),
        language=language.strip(),
        show_id=show.get("id", TMDB_SHOW_ID),
        show_name=show.get("name", "One Piece"),
        show_year=year,
        number_of_episodes=number_of_episodes,
        tmdb_counts=tmdb_counts,
        seasons=tuple(seasons),
    )


def season_title(season: int, name: str | None) -> str:
    """The stored title: TMDB's name verbatim, or the runtime fallback."""
    if name is not None and name.strip():
        return name.strip()
    return f"Stagione {season}"


def fixture_tuples(fixture: Fixture) -> list[tuple[int, int, str]]:
    """The ``[season, count, title]`` rows the fixture projects to."""
    return [
        (snapshot.season, len(snapshot.episodes), season_title(snapshot.season, snapshot.name))
        for snapshot in fixture.seasons
    ]


def absolute_numbers(fixture: Fixture) -> list[int]:
    """Every absolute episode number the fixture claims, in season order."""
    return [episode for snapshot in fixture.seasons for episode in snapshot.episodes]


def build_document(fixture: Fixture) -> dict[str, Any]:
    """The ``anime_seasons.json`` document, with fields in file order."""
    return {
        "version": MAP_VERSION,
        "note": NOTE,
        "shows": [
            {
                "title": fixture.show_name,
                "year": fixture.show_year,
                "provider": f"tmdb:{fixture.show_id}",
                "fetched": fixture.fetched,
                "mode": MAP_MODE,
                "seasons": [list(row) for row in fixture_tuples(fixture)],
            }
        ],
    }


def _scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _render(value: Any, level: int) -> list[str]:
    """Canonical JSON: expanded objects, scalar-only lists kept on one line."""
    pad = "  " * level
    if isinstance(value, dict):
        lines = [pad + "{"]
        entries = list(value.items())
        for index, (key, item) in enumerate(entries):
            rendered = _render(item, level + 1)
            comma = "," if index < len(entries) - 1 else ""
            lines.append(f"{pad}  {json.dumps(key)}: {rendered[0].lstrip()}")
            lines.extend(rendered[1:-1])
            if len(rendered) > 1:
                lines.append(rendered[-1] + comma)
            else:
                lines[-1] += comma
        lines.append(pad + "}")
        return lines
    if isinstance(value, list):
        if not value:
            return [pad + "[]"]
        if all(_scalar(item) for item in value):
            return [pad + "[" + ", ".join(json.dumps(item) for item in value) + "]"]
        lines = [pad + "["]
        for index, item in enumerate(value):
            rendered = _render(item, level + 1)
            comma = "," if index < len(value) - 1 else ""
            lines.extend(rendered[:-1])
            lines.append(rendered[-1] + comma)
        lines.append(pad + "]")
        return lines
    return [pad + json.dumps(value)]


def render(document: Mapping[str, Any]) -> bytes:
    """Deterministic bytes: fixed order, two-space indent, trailing newline."""
    return ("\n".join(_render(dict(document), 0)) + "\n").encode("utf-8")


def render_fixture(document: Mapping[str, Any]) -> bytes:
    """The fixture's own canonical bytes (reviewable UTF-8, trailing newline)."""
    return (json.dumps(dict(document), indent=2, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )


def write_if_changed(path: Path, data: bytes) -> bool:
    """Write only when the bytes differ, so a no-op run never touches mtime."""
    try:
        if path.read_bytes() == data:
            return False
    except FileNotFoundError:
        pass
    fsutil.make_dirs(path.parent)
    fsutil.atomic_write_bytes(path, data)
    return True


def tmdb_get(
    api_key: str,
    path: str,
    *,
    params: Mapping[str, str] | None = None,
    language: str = TMDB_LANGUAGE,
    timeout_s: float = 15.0,
) -> Any:
    """One authenticated TMDB read. ``path`` carries no query string of its own.

    ``params`` exists because a caller that built ``/search/multi?query=...``
    into the path got a second ``?`` glued on, and TMDB then read the whole tail
    as the value of one parameter - a 401 with a valid key. The key travels in
    the query string because that is the only credential style this endpoint
    accepts; it is never logged or stored.
    """
    query = {"api_key": api_key, "language": language, **(params or {})}
    request = urllib.request.Request(
        f"https://api.themoviedb.org/3{path}?{urllib.parse.urlencode(query)}"
    )
    request.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            return json.load(response)
    except urllib.error.URLError as exc:
        raise FixtureError(f"TMDB {path}: {exc}") from exc


def fetch_fixture(
    api_key: str, *, fetched: str, language: str = TMDB_LANGUAGE, timeout_s: float = 15.0
) -> dict[str, Any]:
    """Re-fetch ``tv/37854`` plus every season; trimmed to what the map uses.

    The key travels in the query string because that is the only credential
    style this TMDB endpoint accepts; it is never logged or stored.
    """
    show = tmdb_get(api_key, f"/tv/{TMDB_SHOW_ID}", language=language, timeout_s=timeout_s)
    tmdb_seasons = [
        {
            "season_number": row["season_number"],
            "name": row["name"],
            "episode_count": row["episode_count"],
        }
        for row in show.get("seasons", [])
    ]
    seasons: list[dict[str, Any]] = []
    for number in sorted(
        row["season_number"] for row in tmdb_seasons if row["season_number"] >= 1
    ):
        payload = tmdb_get(
            api_key,
            f"/tv/{TMDB_SHOW_ID}/season/{number}",
            language=language,
            timeout_s=timeout_s,
        )
        seasons.append(
            {
                "season_number": payload["season_number"],
                "name": payload["name"],
                "episode_numbers": [
                    episode["episode_number"] for episode in payload.get("episodes", [])
                ],
            }
        )
    return {
        "fetched": fetched,
        "language": language,
        "show": {
            "id": show["id"],
            "name": show["name"],
            "first_air_date": show["first_air_date"],
            "number_of_episodes": show["number_of_episodes"],
            "number_of_seasons": show["number_of_seasons"],
            "tmdb_seasons": tmdb_seasons,
        },
        "seasons": seasons,
    }


__all__ = [
    "FIXTURE_NAME",
    "MAP_MODE",
    "MAP_NAME",
    "MAP_VERSION",
    "NOTE",
    "Fixture",
    "FixtureError",
    "SeasonSnapshot",
    "absolute_numbers",
    "build_document",
    "default_fixture_path",
    "default_map_path",
    "fetch_fixture",
    "fixture_tuples",
    "is_offline",
    "load_fixture",
    "parse_fixture",
    "render",
    "render_fixture",
    "season_title",
    "tmdb_api_key",
    "write_if_changed",
]

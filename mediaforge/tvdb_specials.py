"""TheTVDB episode ids for the episodes a layout appends past TMDB's numbering.

TMDB files a series' finale specials in ``Season 00``; the library places them at
the end of the season they continue (``docs/derived-layouts.md``).  TheTVDB's
aired order already numbers them where the library puts them - Attack on Titan's
Final Chapters are TVDB ``S04E29``/``S04E30`` - so an NFO can state the episode's
TVDB id as well as its TMDB one, and whichever provider is ever switched on finds
it.

Episode ids are the one thing no source this tool already reads can answer: Jikan
has none, TMDB's are its own, and the AniBridge snapshot stops at the season.  So
they live in a measured snapshot (``plugins/anime_specials.json``), one row per
episode, each carrying the coordinate it was read at and how it was read.  A row
missing for an episode costs that episode its TVDB id and nothing else: the
placement is decided elsewhere and never depends on this file.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any


class SpecialsError(ValueError):
    """The measured specials snapshot is unreadable or contradicts itself."""


@dataclass(frozen=True, slots=True)
class Table:
    """Every measured TVDB episode id, by ``(show, season, episode)``."""

    rows: dict[tuple[int, int, int], int]
    source: str
    measured: str

    def id_of(self, show: int, season: int, episode: int) -> int | None:
        return self.rows.get((show, season, episode))


EMPTY = Table(rows={}, source="", measured="")


def _int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse(document: object, *, source: str = "<specials>") -> Table:
    """Validate a measured specials document."""
    if not isinstance(document, dict):
        raise SpecialsError(f"{source}: expected an object at the top level")
    if document.get("version") != 1:
        raise SpecialsError(f"{source}: unsupported version {document.get('version')!r}")
    measured = document.get("measured")
    if not isinstance(measured, str):
        raise SpecialsError(f"{source}: 'measured' must be a date string")
    try:
        date.fromisoformat(measured)
    except ValueError as exc:
        raise SpecialsError(f"{source}: 'measured' must be YYYY-MM-DD") from exc
    rows: dict[tuple[int, int, int], int] = {}
    for index, raw in enumerate(document.get("episodes") or []):
        where = f"{source}: episodes[{index}]"
        if not isinstance(raw, dict):
            raise SpecialsError(f"{where}: expected an object")
        show, season, episode, told = (
            raw.get("tvdb_show"),
            raw.get("season"),
            raw.get("episode"),
            raw.get("id"),
        )
        if not _int(show) or show < 1:
            raise SpecialsError(f"{where}: 'tvdb_show' must be a positive integer")
        if not _int(season) or season < 1:
            raise SpecialsError(f"{where}: 'season' must be a positive integer")
        if not _int(episode) or episode < 1:
            raise SpecialsError(f"{where}: 'episode' must be a positive integer")
        if not _int(told) or told < 1:
            raise SpecialsError(f"{where}: 'id' must be a positive integer")
        key = (show, season, episode)
        if key in rows:
            raise SpecialsError(f"{where}: tvdb_show:{show}:s{season}e{episode} is listed twice")
        rows[key] = told
    return Table(
        rows=rows,
        source=str(document.get("source") or ""),
        measured=measured,
    )


def load(path: Path | None) -> Table:
    """Read the measured snapshot; an absent file is an empty table."""
    if path is None:
        return EMPTY
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return EMPTY
    except (OSError, ValueError) as exc:
        raise SpecialsError(f"{path}: {exc}") from exc
    return parse(raw, source=path.name)


def document(table: Table) -> dict[str, Any]:
    """The snapshot as the file carries it, so a regenerated file is reviewable."""
    return {
        "version": 1,
        "source": table.source,
        "measured": table.measured,
        "episodes": [
            {"tvdb_show": show, "season": season, "episode": episode, "id": told}
            for (show, season, episode), told in sorted(table.rows.items())
        ],
    }


__all__ = ["EMPTY", "SpecialsError", "Table", "document", "load", "parse"]

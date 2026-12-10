"""A source folder the metadata provider files as a film, not a season of a show.

``anime_derived.json`` states where each folder's window starts in its show's
flattened episode list, and a film has no such window - so it carries no entry
there.  A folder with no entry keeps the name-ordinal layout (``Season 01`` of a
one-episode series), which is right for a partial run and wrong for a film: a
tile shaped like a season list stays a *Series* even in a mixed library
(measured 2026-12-10, ``docs/anime-mixed-library.md``).

The same derivation already decides which folders are films - it is the
``single`` row whose reason is the snapshot filing it as a TMDB film - so that
decision travels in the document's ``films`` list and this module reads it.  The
pipeline has no network access and a rerun must be deterministic, so the answer
is *data*, exactly like the layouts beside it.

Only the TMDB film id travels, and it is both the plan and the evidence: a folder
is a film here because the pinned AniBridge snapshot files it as exactly one
TMDB film and in no season of any show, and ``<tmdbid>`` in ``movie.nfo`` is what
pins the resulting Jellyfin item.  The folder name decides nothing - three of the
five real tiles carry no ``Movie``/``Film`` in their name.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


class FilmsError(ValueError):
    """A layout document's ``films`` list is unreadable or self-contradictory."""


@dataclass(frozen=True, slots=True)
class FilmRecord:
    """One source folder, and the TMDB film it is."""

    folder: str
    tmdb: int


def _key(name: str) -> str:
    return " ".join(name.split()).casefold()


def _int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _record(raw: object, where: str) -> FilmRecord:
    if not isinstance(raw, dict):
        raise FilmsError(f"{where}: expected an object")
    folder = raw.get("folder")
    if not isinstance(folder, str) or not folder.strip():
        raise FilmsError(f"{where}: 'folder' must be a non-empty string")
    tmdb = raw.get("tmdb")
    if not _int(tmdb) or tmdb < 1:
        raise FilmsError(f"{where}: 'tmdb' must be a positive integer")
    return FilmRecord(folder=folder.strip(), tmdb=tmdb)


def parse(document: object, *, source: str = "<films>") -> dict[str, FilmRecord]:
    """Validate the ``films`` list. A document with no such key names no film."""
    if not isinstance(document, Mapping):
        raise FilmsError(f"{source}: expected an object at the top level")
    raw_films = document.get("films")
    if raw_films is None:
        return {}
    if not isinstance(raw_films, list):
        raise FilmsError(f"{source}: 'films' must be a list")
    records: dict[str, FilmRecord] = {}
    for index, raw in enumerate(raw_films):
        record = _record(raw, f"{source}: films[{index}]")
        key = _key(record.folder)
        if key in records:
            raise FilmsError(f"{source}: {record.folder!r} is listed twice")
        records[key] = record
    return records


def find(records: Mapping[str, FilmRecord], folder: str | None) -> FilmRecord | None:
    """The film record for a source folder, ignoring case and surrounding space."""
    if not folder:
        return None
    return records.get(_key(folder))


def load(path: Path | None) -> dict[str, FilmRecord]:
    """Read a layout document's films. No path, or no file, simply names no film."""
    if path is None:
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise FilmsError(f"{path}: {exc}") from exc
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise FilmsError(f"{path}: not valid JSON ({exc})") from exc
    return parse(document, source=path.name)


__all__ = [
    "FilmRecord",
    "FilmsError",
    "find",
    "load",
    "parse",
]

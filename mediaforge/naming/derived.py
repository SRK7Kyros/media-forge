"""A season layout derived from a title's relations and air dates, not its name.

The name-ordinal fold in :mod:`mediaforge.naming.split_seasons` reads a trailing
number in a folder name as a season (``Fairy Tail 2`` -> season 2) and restarts
its episodes at 1.  That is right for a provider that numbers its siblings, and
wrong for one that does not: ``Jujutsu Kaisen 2`` is the second *series* of a
show TMDB files as one season, so its episodes are S01E25-E47, not S02E01-E23.

The authority here is a derived record per source folder, produced from the
title's relation chain on MAL (the entry's first air date, last air date and
episode count) laid onto the metadata provider's own episode list ordered by air
date.  The record states where that folder's window *starts* in the provider's
flattened episode list (``base``), how many files it holds, and the provider's
season sizes - never a season number read from a name.

The layout is *data*, never a live lookup, exactly like
``plugins/anime_seasons.json``: the pipeline has no network access and a rerun
must be deterministic, so ``plugins/anime_derived.json`` records the derivation
and the date it was taken.  A folder with no record keeps today's behaviour,
which is what leaves a partial run (One Piece holds E0385-E1180) untouched.

A record may also carry ``"pin": true``, and only then does the folder's
``tvshow.nfo`` state the provider id.  The flag is off by default because a pin
merges every folder of that show into one series, which is a library shape
decision rather than a consequence of a better season layout.

Placement is by *position* - the n-th ordinary file of a folder, counted in
label order - because a folder the provider split off restarts its labels at 1
while the numbering it belongs to does not.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


class DerivedError(ValueError):
    """``anime_derived.json`` is unreadable or self-contradictory."""


@dataclass(frozen=True, slots=True)
class DerivedRecord:
    """One source folder's window in its show's flattened episode list."""

    folder: str
    tmdb: int
    base: int
    seasons: tuple[tuple[int, int], ...]
    files: int
    specials: tuple[str, ...] = ()
    pin: bool = False

    @property
    def count(self) -> int:
        """Files the window covers, ignoring the folder's specials."""
        return self.files

    @property
    def pinned_tmdb(self) -> int | None:
        """The id a ``tvshow.nfo`` may state, or ``None``: a pin is opt-in.

        A pin does not label a folder, it **merges** it: two folders of one show
        become one show under two names, sharing the same season item ids and
        episode files (measured on Haikyu!! 4 Part 2, 2026-12-07). Taking it back
        is not an nfo edit either - a stored provider id is as sticky as a stored
        ``DisplayOrder``, so the item's ``ProviderIds`` must be cleared. Deriving
        a layout and merging a library are different decisions, so the id is
        emitted only for a record carrying an explicit ``"pin": true``; a derived
        folder without it gets true numbers and no pin, which is also the shape
        when folders are kept apart on purpose.
        """
        return self.tmdb if self.pin else None

    @property
    def end(self) -> int:
        """0-based position just past this folder's last episode."""
        return self.base + self.files

    def place(self, index: int) -> tuple[int, int] | None:
        """Season and episode of the ``index``-th ordinary file of this folder."""
        if index < 0 or index >= self.files:
            return None
        position = self.base + index
        first = 0
        for season, count in self.seasons:
            if position < first + count:
                return season, position - first + 1
            first += count
        return None

    def season_range(self, season: int) -> tuple[int, int, int] | None:
        """``(first, last, count)`` episodes this folder holds in one season."""
        numbers = [
            spot[1]
            for spot in (self.place(index) for index in range(self.files))
            if spot is not None and spot[0] == season
        ]
        if not numbers:
            return None
        return numbers[0], numbers[-1], len(numbers)


def _int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse(document: object, *, source: str = "<derived>") -> dict[str, DerivedRecord]:
    """Validate a derived document. Unknown keys are ignored."""
    if not isinstance(document, dict):
        raise DerivedError(f"{source}: expected an object at the top level")
    entries = document.get("entries")
    if not isinstance(entries, list):
        raise DerivedError(f"{source}: 'entries' must be a list")
    records: dict[str, DerivedRecord] = {}
    for index, raw in enumerate(entries):
        record = _record(raw, f"{source}: entries[{index}]")
        if record.folder in records:
            raise DerivedError(f"{source}: {record.folder!r} is listed twice")
        records[record.folder] = record
    return records


def _record(raw: object, where: str) -> DerivedRecord:
    if not isinstance(raw, dict):
        raise DerivedError(f"{where}: expected an object")
    folder = raw.get("folder")
    if not isinstance(folder, str) or not folder.strip():
        raise DerivedError(f"{where}: 'folder' must be a non-empty string")
    tmdb = raw.get("tmdb")
    if not _int(tmdb) or tmdb < 1:
        raise DerivedError(f"{where}: 'tmdb' must be a positive integer")
    base = raw.get("base")
    if not _int(base) or base < 0:
        raise DerivedError(f"{where}: 'base' must be a non-negative integer")
    files = raw.get("files")
    if not _int(files) or files < 1:
        raise DerivedError(f"{where}: 'files' must be a positive integer")
    seasons = _seasons(raw.get("seasons"), where)
    specials = raw.get("specials") or []
    if not isinstance(specials, list) or not all(isinstance(s, str) for s in specials):
        raise DerivedError(f"{where}: 'specials' must be a list of names")
    pin = raw.get("pin", False)
    if not isinstance(pin, bool):
        raise DerivedError(f"{where}: 'pin' must be true or false")
    record = DerivedRecord(
        folder=folder.strip(),
        tmdb=tmdb,
        base=base,
        seasons=seasons,
        files=files,
        specials=tuple(specials),
        pin=pin,
    )
    if record.place(files - 1) is None:
        raise DerivedError(
            f"{where}: {files} files from position {base} run past the "
            f"{sum(count for _season, count in seasons)} listed episodes"
        )
    return record


def _seasons(raw: object, where: str) -> tuple[tuple[int, int], ...]:
    if not isinstance(raw, list) or not raw:
        raise DerivedError(f"{where}: 'seasons' must be a non-empty list")
    seasons: list[tuple[int, int]] = []
    for position, pair in enumerate(raw):
        spot = f"{where}: seasons[{position}]"
        if not isinstance(pair, list) or len(pair) != 2 or not all(_int(v) for v in pair):
            raise DerivedError(f"{spot} must be [season, episode_count] integers")
        season, count = pair
        if season < 1:
            raise DerivedError(f"{spot}: season {season} < 1; specials are never derived")
        if count < 1:
            raise DerivedError(f"{spot}: season {season} holds {count} episodes")
        if seasons and season <= seasons[-1][0]:
            raise DerivedError(f"{spot}: seasons must ascend")
        seasons.append((season, count))
    return tuple(seasons)


def find(records: dict[str, DerivedRecord], folder: str) -> DerivedRecord | None:
    """The record for a source folder, ignoring case and surrounding space."""
    wanted = " ".join(folder.split()).casefold()
    for name, record in records.items():
        if " ".join(name.split()).casefold() == wanted:
            return record
    return None


def load(path: Path | None) -> dict[str, DerivedRecord]:
    """Read a derived document. No path, or no file, simply derives nothing."""
    if path is None:
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise DerivedError(f"{path}: {exc}") from exc
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise DerivedError(f"{path}: not valid JSON ({exc})") from exc
    return parse(document, source=path.name)


__all__ = [
    "DerivedError",
    "DerivedRecord",
    "find",
    "load",
    "parse",
]

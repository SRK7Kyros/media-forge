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

A record may instead carry ``"merge_into"``, the sibling folder this one
continues (``Haikyu!! 4 Part 2 (2020)`` continues ``Haikyu!! 4 (2020)``): its
episodes are then planned into that folder's tile, which is how a provider that
published one cour as its own entry stops being a second series.  It is a
*path* statement like the pin is an id statement, so the two are mutually
exclusive, and the named folder must exist in the same source root or the run
is refused rather than guessed.

Placement is by *position* - the n-th ordinary file of a folder, counted in
label order - because a folder the provider split off restarts its labels at 1
while the numbering it belongs to does not.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)


class DerivedError(ValueError):
    """``anime_derived.json`` is unreadable or self-contradictory."""


@dataclass(frozen=True, slots=True)
class AppendedEpisode:
    """One file TMDB files in ``Season 00`` but the layout appends to a real season.

    ``anime-layout`` resolves a main-chain continuation that TMDB parks among the
    specials (``Attack on Titan``'s Final Chapters) to the episode number right
    after the season it continues, and records here what the *special's* own TMDB
    entry states.  The pipeline has no network access, so the episode's title,
    plot, air date, runtime and provider ids travel in the document itself and the
    episode ``.nfo`` can name the episode even though TMDB has no such number.

    Two ids are recorded on purpose: TMDB's own season-0 episode, and TheTVDB's
    episode at the coordinate the library puts it (its aired order already
    numbers Attack on Titan's finale as S04E29/E30).  Whichever provider is later
    switched on finds the episode by one of them.
    """

    season: int
    episode: int
    title: str
    plot: str | None = None
    aired: date | None = None
    runtime: int | None = None
    tmdb: int | None = None
    tvdb: int | None = None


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
    merge_into: str | None = None
    appended: tuple[AppendedEpisode, ...] = ()

    def appended_for(self, season: int, episode: int) -> AppendedEpisode | None:
        """The recorded metadata of one appended episode, by its final numbers."""
        for entry in self.appended:
            if entry.season == season and entry.episode == episode:
                return entry
        return None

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
        a layout and merging a library are different decisions, so this stays
        ``None`` unless a record carries an explicit ``"pin": true``.
        """
        return self.tmdb if self.pin else None

    @property
    def tvshow_tmdb(self) -> int | None:
        """The id the tile's own ``tvshow.nfo`` states.

        A record that owns a tile (no ``merge_into``) is the one folder whose
        series item must resolve to its TMDB show: without the id Jellyfin falls
        back to matching the folder name, and a derived title can fail that search
        and end up with no metadata at all (measured on Attack on Titan, whose
        tile listed episodes from TMDB while its series item named no ids).  It
        cannot merge anything, because every other folder of that show writes no
        ``tvshow.nfo``.
        """
        if self.merge_into is None:
            return self.tmdb
        return self.pinned_tmdb

    @property
    def end(self) -> int:
        """0-based position just past this folder's last episode."""
        return self.base + self.files

    def position(self, spot: int) -> tuple[int, int] | None:
        """Season and episode at a 0-based position in the show's episode list."""
        if spot < 0:
            return None
        first = 0
        for season, count in self.seasons:
            if spot < first + count:
                return season, spot - first + 1
            first += count
        return None

    def place(self, index: int) -> tuple[int, int] | None:
        """Season and episode of the ``index``-th ordinary file of this folder."""
        if index < 0 or index >= self.files:
            return None
        return self.position(self.base + index)

    def season_range(
        self,
        season: int,
        extra: Sequence[tuple[int, int]] = (),
    ) -> tuple[int, int, int] | None:
        """``(first, last, count)`` episodes this tile holds in one season.

        ``extra`` carries the ``(base, files)`` windows of every folder planned
        into the same tile.  A folder that owns a tile writes its ``season.nfo``,
        so the range has to describe the whole tile: ``Attack on Titan``'s Season
        3 is 22 episodes made of two folders, and the owner's own 12 alone would
        tell Jellyfin - which writes this file over the provider's own season -
        that the season ends at 12.

        Appended episodes count too: they sit in the season the record names even
        though TMDB files them among the specials.
        """
        numbers = {
            spot[1]
            for base, files in ((self.base, self.files), *extra)
            for index in range(files)
            if (spot := self.position(base + index)) is not None and spot[0] == season
        }
        numbers.update(entry.episode for entry in self.appended if entry.season == season)
        if not numbers:
            return None
        ordered = sorted(numbers)
        return ordered[0], ordered[-1], len(ordered)


def _int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _key(name: str) -> str:
    return " ".join(name.split()).casefold()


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
    for record in records.values():
        mother = find(records, record.merge_into) if record.merge_into else None
        if mother is not None and mother.tmdb != record.tmdb:
            raise DerivedError(
                f"{source}: {record.folder!r} merges into {mother.folder!r} but "
                f"the two records name different shows ({record.tmdb} vs {mother.tmdb})"
            )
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
    appended = _appended(raw.get("appended"), where)
    merge_into = raw.get("merge_into")
    if merge_into is not None:
        if not isinstance(merge_into, str) or not merge_into.strip():
            raise DerivedError(f"{where}: 'merge_into' must be a non-empty string")
        merge_into = merge_into.strip()
        if _key(merge_into) == _key(folder):
            raise DerivedError(f"{where}: 'merge_into' names the record's own folder")
        if pin:
            raise DerivedError(
                f"{where}: 'pin' and 'merge_into' are two ways to merge one show; pick one"
            )
    record = DerivedRecord(
        folder=folder.strip(),
        tmdb=tmdb,
        base=base,
        seasons=seasons,
        files=files,
        specials=tuple(specials),
        pin=pin,
        merge_into=merge_into,
        appended=appended,
    )
    if record.place(files - 1) is None:
        raise DerivedError(
            f"{where}: {files} files from position {base} run past the "
            f"{sum(count for _season, count in seasons)} listed episodes"
        )
    for entry in appended:
        if not _admitted(record, entry):
            raise DerivedError(
                f"{where}: an appended episode names S{entry.season:02d}E{entry.episode:02d}, "
                f"which is neither placed by this record nor directly after its window"
            )
    return record


def _admitted(record: DerivedRecord, entry: AppendedEpisode) -> bool:
    """An appended episode is inside this window, or right after it.

    The folder that holds the file records it inside (its own ``place`` covers
    it); the tile's root records the same episode after its window, so the
    season it lands in is described with its real episode count.
    """
    first = 0
    for season, count in record.seasons:
        if season == entry.season:
            return first + entry.episode - 1 >= record.base and entry.episode <= count
        first += count
    return False


def _appended(raw: object, where: str) -> tuple[AppendedEpisode, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise DerivedError(f"{where}: 'appended' must be a list")
    entries: list[AppendedEpisode] = []
    for position, item in enumerate(raw):
        spot = f"{where}: appended[{position}]"
        if not isinstance(item, dict):
            raise DerivedError(f"{spot}: expected an object")
        season = item.get("season")
        episode = item.get("episode")
        if not _int(season) or season < 1:
            raise DerivedError(f"{spot}: 'season' must be a positive integer")
        if not _int(episode) or episode < 1:
            raise DerivedError(f"{spot}: 'episode' must be a positive integer")
        title = item.get("title")
        if not isinstance(title, str) or not title.strip():
            raise DerivedError(f"{spot}: 'title' must be a non-empty string")
        plot = item.get("plot")
        if plot is not None and not isinstance(plot, str):
            raise DerivedError(f"{spot}: 'plot' must be a string")
        aired = item.get("aired")
        if aired is not None:
            if not isinstance(aired, str):
                raise DerivedError(f"{spot}: 'aired' must be YYYY-MM-DD")
            try:
                aired = date.fromisoformat(aired)
            except ValueError as exc:
                raise DerivedError(f"{spot}: 'aired' must be YYYY-MM-DD") from exc
        runtime = item.get("runtime")
        if runtime is not None and (not _int(runtime) or runtime < 1):
            raise DerivedError(f"{spot}: 'runtime' must be a positive integer")
        tmdb = item.get("tmdb")
        if tmdb is not None and (not _int(tmdb) or tmdb < 1):
            raise DerivedError(f"{spot}: 'tmdb' must be a positive integer")
        tvdb = item.get("tvdb")
        if tvdb is not None and (not _int(tvdb) or tvdb < 1):
            raise DerivedError(f"{spot}: 'tvdb' must be a positive integer")
        entries.append(
            AppendedEpisode(
                season=season,
                episode=episode,
                title=title.strip(),
                plot=plot,
                aired=aired,
                runtime=runtime,
                tmdb=tmdb,
                tvdb=tvdb,
            )
        )
    return tuple(entries)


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
    wanted = _key(folder)
    for name, record in records.items():
        if _key(name) == wanted:
            return record
    return None


def tile_windows(
    records: dict[str, DerivedRecord], folder: str
) -> tuple[tuple[int, int], ...]:
    """``(base, files)`` of every record planned into ``folder``'s tile.

    The folder named is the tile's owner; every record whose ``merge_into`` names
    it shares the same library folder, so a season's own description has to span
    all of them.
    """
    wanted = _key(folder)
    windows: list[tuple[int, int]] = []
    for name, record in sorted(records.items()):
        if _key(name) == wanted:
            windows.append((record.base, record.files))
        elif record.merge_into is not None and _key(record.merge_into) == wanted:
            windows.append((record.base, record.files))
    return tuple(windows)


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

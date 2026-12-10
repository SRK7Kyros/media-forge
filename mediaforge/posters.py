"""Give a tile the poster Jellyfin cannot fetch for it.

Some clone folders are arcs, parts or a film in a tv library - "Demon Slayer -
Kimetsu no Yaiba Hashira Training Arc", "Haikyu!! Movie - The Dumpster Battle",
"Jujutsu Kaisen 3 - The Culling Game Part 1". Jellyfin searches TMDB with the
folder name, finds no series, stores no provider id, and therefore has nothing
to ask for an image either: the tile is blank. Measured 2026-12-09 on this host,
15 of the 42 anime series carried an empty ``ProviderIds`` for that reason.

media-forge writes no artwork, so nothing here repairs that on its own, and the
``poster.jpg`` files that do exist beside those folders today were placed by
hand: rename a title folder, or rebuild the clone, and the blank tile is back.
This module is the deliberate, networked half that makes it reproducible. It
asks TMDB for the title and writes ``poster.jpg`` beside the folder, where a
local image always beats a remote provider in Jellyfin.

The target set is the server's own answer, never a guess from a name: an item
whose ``ProviderIds`` is empty is exactly one Jellyfin could not resolve, and a
Season item whose ``ImageTags`` carries no ``Primary`` is exactly one with a
blank tile. A folder that already holds a poster is reported ``kept`` and left
untouched, so a second run writes nothing; ``refresh`` is the only thing that
rewrites one. Nothing is written outside the clone library, which keeps a title
folder that is itself a link to another volume from landing a file in a source
tree.

A season tile is a second, narrower problem (measured 2026-12-09: 18 of the 71
anime Season items had no image, 0 of the Shows library's 52). Its art must be
that season's own - the show's poster reused under a season is what the season
tile exists to avoid - so the show is resolved first (the server's stored TMDB
id when the parent carries one, the query ladder otherwise) and then one season
of it is chosen: the item's own number when the server resolved the parent, and
otherwise the season TMDB names after the folder's words, else the number the
folder claims, else the season that started in the folder's year. A season whose
art is missing on TMDB, or is byte-for-byte the show's own poster, is reported
``no-art`` and writes nothing: a wrong season is worse than a blank tile.

**The clone is the only durable place for a cover, because Jellyfin keeps the
rest of it in server state.** An image Jellyfin fetched is a row in
``BaseItemImageInfos`` pointing at a file under its own ``metadata/library``, and
deleting a library's item cascades both away (measured 2026-12-10: the Anime
library's 5 158 items went to zero image rows when its stale ``CollectionFolder``
was deleted to make it mixed). A file the clone holds is served from the clone
instead and is re-adopted by any later scan - which is why this writes
``poster.jpg``, ``backdrop.jpg``, ``logo.png`` and ``landscape.jpg`` beside a
title, ``poster.jpg`` beside a season, and ``<stem>-thumb.jpg`` beside an episode,
all named exactly as Jellyfin's local provider looks for them.

Those bytes are expensive to fetch and easy to lose, so a **mirror** is read
first: a copy of Jellyfin's ``metadata/library`` tree (a volume shadow copy is
one) is keyed by the same path-derived item id the re-created library uses, and
holds the exact image the tile used to show. TMDB is asked only for what the
mirror does not have, and a name it has nothing for is reported rather than
stuffed with a wrong picture.
"""

from __future__ import annotations

import re
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import anime_map, fsutil, thumbs
from .jellyfin import LibraryItem

POSTER_NAME = "poster.jpg"
BACKDROP_NAME = "backdrop.jpg"
LOGO_NAME = "logo.png"
LANDSCAPE_NAME = "landscape.jpg"
#: An episode's own thumbnail is named after the video file it belongs to, never
#: ``poster.jpg``: the season folder holds one file per episode, and Jellyfin
#: pairs a ``<stem>-thumb.jpg`` with ``<stem>.mkv`` (measured 2026-12-10 on
#: Jellyfin 12.4: the ep6 item gained ``Primary`` from exactly that name).
THUMB_SUFFIX = "-thumb.jpg"

#: Everything a title tile carries, in the order a blank tile is filled.
TITLE_ART = (POSTER_NAME, BACKDROP_NAME, LOGO_NAME, LANDSCAPE_NAME)
SEASON_ART = (POSTER_NAME,)
IMAGE_URL = "https://image.tmdb.org/t/p/w780{path}"
BACKDROP_URL = "https://image.tmdb.org/t/p/w1280{path}"
LOGO_URL = "https://image.tmdb.org/t/p/w500{path}"

#: The names TMDB can supply. A landscape image is a 16:9 crop it does not offer
#: as its own asset, so that one comes from a mirror or not at all.
TMDB_NAMES = frozenset({POSTER_NAME, BACKDROP_NAME, LOGO_NAME})

#: What the command may report for one folder. ``WROTE`` means the file is on
#: disk now; ``WOULD_WRITE`` is the same decision with ``dry_run`` on.
WROTE = "wrote"
WOULD_WRITE = "would-write"
KEPT = "kept"
NO_MATCH = "no-match"
NO_ART = "no-art"
FAILED = "failed"
#: Where a written file came from. ``MIRROR`` is a snapshot of Jellyfin's own
#: metadata folder - the exact bytes the server used to serve - and ``TMDB`` is
#: the network. The mirror is preferred: no quota, no re-encoding, no drift.
MIRROR = "mirror"
TMDB = "tmdb"
#: And the last resort, for an episode no still exists for: a frame of the
#: episode itself (:mod:`mediaforge.thumbs`). Never a substitute for a still - it
#: is asked for only after the mirror came back empty.
FRAME = "frame"

SEARCH_KINDS = frozenset({"tv", "movie"})
TV_ONLY = frozenset({"tv"})
#: A trailing qualifier an arc folder adds after its show: dropping it is what
#: turns "Haikyu!! 4 Part 2" into a query TMDB can answer.
DROP_TOKENS = frozenset({"arc", "part", "movie", "final", "series", "season"})
#: A match must cover at least half the query and half its own name, scored out
#: of 100 before the year and poster bonuses. Below this, a name is only noise.
MIN_SCORE = 60
YEAR_SLACK = 1
#: The words an arc folder adds to its show's name and TMDB does not repeat in
#: the season's title. ``final`` is deliberately **not** here: TMDB names the
#: seasons these folders hold "The Final Season" and "Final Series" (measured
#: 2026-12-09 on Attack on Titan, My Hero Academia and Fairy Tail), and that
#: word is the only thing that tells them apart from the show's earlier ones.
SEASON_STOP_TOKENS = frozenset({"and", "arc", "movie", "of", "part", "season", "series", "the"})
#: A folder name may claim a season outright ("Haikyu!! 4 Part 2"). Above this
#: the number belongs to the title, not to a season, and is not a claim at all.
MAX_SEASON_NUMBER = 99

FetchJson = Callable[[str, Mapping[str, str]], Mapping[str, Any]]
FetchBytes = Callable[[str], bytes]
#: ``(item id, image file name) -> the bytes an image mirror holds``, ``None``
#: when the mirror has nothing for that item.
FetchFile = Callable[[str, str], bytes | None]

_YEAR_AT_END = re.compile(r"\s*\((\d{4})\)\s*$")


@dataclass(frozen=True, slots=True)
class Target:
    """One file to put in the clone: a title's art, a season's, or an episode's.

    ``season`` is the item's own season number when this target is a Season
    item, and ``None`` for a Series or Movie. ``series_tmdb`` is the TMDB id the
    server already stored for the parent series, which is what makes the item's
    number trustworthy; an arc folder has none of those. ``film`` marks a movie:
    for a season target, a parent that resolved as a film, so the folder is ours
    and TMDB has nothing to offer for it. ``tmdb`` is the id media-forge itself
    already holds for the folder, which removes the name search entirely.

    A non-empty ``stem`` makes this an **episode**: ``folder`` is the season
    directory and the thumbnail is ``<stem>-thumb.jpg`` beside ``<video>``.
    ``video`` is the file a frame may be taken out of, and ``item_id`` is what a
    mirror is keyed by - Jellyfin's own ``metadata/library`` folders are named
    after the item, so it is the only handle a restore has.
    """

    library: str
    name: str
    folder: Path
    item_id: str = ""
    season: int | None = None
    series_tmdb: str = ""
    film: bool = False
    tmdb: str = ""
    stem: str = ""
    video: Path | None = None


@dataclass(frozen=True, slots=True)
class Outcome:
    target: Target
    status: str
    detail: str
    #: ``(file name, source)`` for every file this target produced, so a caller
    #: can count what came from a mirror and what came from the network.
    files: tuple[tuple[str, str], ...] = ()


def art_names(target: Target, art: Iterable[str] = SEASON_ART) -> tuple[str, ...]:
    """The files this target should hold. ``art`` is only ever a title's list."""
    if target.stem:
        return (target.stem + THUMB_SUFFIX,)
    if target.season is not None:
        return tuple(SEASON_ART)
    return tuple(art)


def titles(
    library: str,
    items: Iterable[LibraryItem],
    library_root: Path,
    identity: Mapping[str, tuple[str, str]] | None = None,
    *,
    unresolved_only: bool = False,
) -> list[Target]:
    """Every Series and Movie item inside the clone, in folder order.

    ``identity`` maps a folder name to ``(kind, tmdb id)`` - what media-forge's
    own layout document already states - so a title never has to be found by
    searching for its name. A folder absent from it falls back to the ladder.
    ``unresolved_only`` keeps the items whose ``ProviderIds`` is empty, which is
    exactly what Jellyfin could not name.
    """
    known = identity or {}
    found: list[Target] = []
    for item in items:
        if item.kind not in ("Series", "Movie"):
            continue
        if unresolved_only and item.provider_ids:
            continue
        # A Series names its folder; a Movie names the video inside it (measured
        # 2026-12-10), so the tile is the path itself when it is a directory.
        where = Path(item.path)
        folder = where if where.is_dir() else where.parent
        if not folder.is_dir() or not inside(folder, library_root):
            continue
        kind, tmdb = known.get(folder.name.casefold(), ("", ""))
        found.append(
            Target(
                library=library,
                name=item.name,
                folder=folder,
                item_id=item.item_id,
                film=item.kind == "Movie" or kind == "movie",
                tmdb=tmdb or item.tmdb_id,
            )
        )
    return found


def seasons(
    library: str,
    items: Iterable[LibraryItem],
    library_root: Path,
    identity: Mapping[str, tuple[str, str]] | None = None,
    *,
    blank_only: bool = False,
) -> list[Target]:
    """Every Season item inside the clone, in folder order.

    A season needs one thing a series does not: the show to ask about. The
    server's stored TMDB id for the parent is used when it has one, so the
    item's own season number can be trusted; media-forge's own layout document
    gives the same id for a folder the server never resolved, and only a folder
    in neither is left to the name ladder. ``blank_only`` keeps the tiles whose
    ``ImageTags`` carries no ``Primary``.
    """
    known = identity or {}
    parents = {item.item_id: item for item in items if item.kind in ("Series", "Movie")}
    found: list[Target] = []
    for item in items:
        if item.kind != "Season" or item.index_number is None:
            continue
        if blank_only and item.has_image:
            continue
        folder = Path(item.path)
        if not folder.is_dir() or not inside(folder, library_root):
            continue
        parent = parents.get(item.series_id)
        series = parent is not None and parent.kind == "Series"
        _, tmdb = known.get(folder.parent.name.casefold(), ("", ""))
        found.append(
            Target(
                library=library,
                name=folder.parent.name,
                folder=folder,
                item_id=item.item_id,
                season=item.index_number,
                series_tmdb=(parent.tmdb_id if series else "") or tmdb,
                film=parent is not None and parent.kind == "Movie",
            )
        )
    return found


def episodes(
    library: str, items: Iterable[LibraryItem], library_root: Path
) -> list[Target]:
    """Every Episode item inside the clone, one thumbnail each, in folder order.

    The thumbnail's name comes from the video file, not from the item: Jellyfin
    looks for ``<stem>-thumb.jpg`` beside ``<stem>.mkv``, so the stem is taken
    from the path the item already states.
    """
    found: list[Target] = []
    for item in items:
        if item.kind != "Episode":
            continue
        video = Path(item.path)
        folder = video.parent
        if not video.is_file() or not inside(folder, library_root):
            continue
        found.append(
            Target(
                library=library,
                name=item.name,
                folder=folder,
                item_id=item.item_id,
                stem=video.stem,
                video=video,
            )
        )
    return found


def targets(
    library: str, items: Iterable[LibraryItem], library_root: Path
) -> list[Target]:
    """The items Jellyfin could not resolve, in folder order, never outside the clone."""
    return titles(library, list(items), library_root, unresolved_only=True)


def season_targets(
    library: str, items: Iterable[LibraryItem], library_root: Path
) -> list[Target]:
    """The Season items with a blank tile, in folder order, never outside the clone."""
    return seasons(library, list(items), library_root, blank_only=True)



def inside(path: Path, root: Path) -> bool:
    """True when ``path`` lives under ``root`` *after* resolving links.

    Resolution is the point: a clone title folder may be a link to another
    volume, and a poster written through it would land in that volume's tree.
    """
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def split_year(folder_name: str) -> tuple[str, str]:
    """``'Haikyu!! 4 Part 2 (2020)'`` -> ``('Haikyu!! 4 Part 2', '2020')``."""
    match = _YEAR_AT_END.search(folder_name)
    if not match:
        return folder_name.strip(), ""
    return folder_name[: match.start()].strip(), match.group(1)


def words(text: object) -> list[str]:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").casefold()).split()


def tokens(text: object) -> frozenset[str]:
    return frozenset(words(text))


def candidates(title: str) -> list[str]:
    """Queries to try, most specific first.

    The full title, then each shorter `` - `` prefix, then those with a trailing
    numeric or qualifier word dropped. That ladder is what resolves an arc to
    the show it belongs to without a hand-written mapping.
    """
    segments = [part.strip() for part in title.split(" - ") if part.strip()]
    found: list[str] = []
    for count in range(len(segments), 0, -1):
        head = " - ".join(segments[:count])
        for text in (head, *_trimmed(head)):
            if text and text not in found:
                found.append(text)
    return found


def _trimmed(text: str) -> list[str]:
    words = text.split()
    trimmed: list[str] = []
    while len(words) > 1 and (words[-1].isdigit() or words[-1].casefold() in DROP_TOKENS):
        words = words[:-1]
        trimmed.append(" ".join(words))
    return trimmed


def score(entry: Mapping[str, Any], *, query: str, year: str) -> int:
    """How well one search result answers one query, 0 for unrelated.

    A result must cover at least half the query, and either half its own name or
    start with the query's words in order - that second branch is what lets the
    short query ``'Demon Slayer'`` reach ``'Demon Slayer: Kimetsu no Yaiba'``
    while a long unrelated title that merely contains the words stays out. Each
    of the four title fields is scored on its own tokens, never on their union,
    so a translation cannot borrow relevance from an original title.
    """
    wanted_words = words(query)
    wanted = frozenset(wanted_words)
    best = 0
    for field in ("name", "title", "original_name", "original_title"):
        name_words = words(entry.get(field))
        name_tokens = frozenset(name_words)
        if not name_tokens:
            continue
        shared = len(name_tokens & wanted)
        if not shared:
            continue
        covered_query = shared / len(wanted)
        covered_name = shared / len(name_tokens)
        if covered_query < 0.5:
            continue
        if covered_name < 0.5 and name_words[: len(wanted_words)] != wanted_words:
            continue
        total = round(100 * (0.6 * covered_query + 0.4 * covered_name))
        total += _year_bonus(entry, year)
        if str(entry.get("poster_path") or "").strip():
            total += 2
        best = max(best, total)
    return best


def _year_bonus(entry: Mapping[str, Any], year: str) -> int:
    date = str(entry.get("first_air_date") or entry.get("release_date") or "")
    if not (date[:4].isdigit() and year.isdigit()):
        return 0
    delta = abs(int(date[:4]) - int(year))
    if delta == 0:
        return 10
    return 4 if delta <= YEAR_SLACK else 0


def pick(
    results: Iterable[Mapping[str, Any]],
    *,
    query: str,
    year: str,
    kinds: frozenset[str] = SEARCH_KINDS,
) -> Mapping[str, Any] | None:
    """The most confident result, poster or not: a scored title with no art is
    reported as such instead of being hidden behind a weaker one that has it."""
    ranked: list[tuple[int, float, Mapping[str, Any]]] = []
    for entry in results:
        if str(entry.get("media_type") or "") not in kinds:
            continue
        points = score(entry, query=query, year=year)
        if points >= MIN_SCORE:
            ranked.append((points, _popularity(entry), entry))
    if not ranked:
        return None
    ranked.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return ranked[0][2]


def _popularity(entry: Mapping[str, Any]) -> float:
    try:
        return float(entry.get("popularity") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def resolve(
    fetch_json: FetchJson,
    *,
    title: str,
    year: str,
    kinds: frozenset[str] = SEARCH_KINDS,
) -> tuple[Mapping[str, Any] | None, str]:
    """Walk :func:`candidates` until one query gets a confident answer.

    Each query is scored against the *query*, never against the whole folder
    name: that is what lets the ladder work at all, since a short query like
    ``'Solo Leveling'`` only looks weak next to the arc it belongs to. ``kinds``
    narrows the answer to what the caller can use - a season needs a show, so a
    compilation film that shares the folder's name is not an answer.
    """
    for query in candidates(title):
        payload = fetch_json("/search/multi", {"query": query, "include_adult": "false"})
        entry = pick(payload.get("results") or [], query=query, year=year, kinds=kinds)
        if entry is not None:
            return entry, query
    return None, ""


def apply(
    chosen: Iterable[Target],
    *,
    fetch_json: FetchJson | None,
    fetch_bytes: FetchBytes | None,
    fetch_file: FetchFile | None = None,
    grab_frame: thumbs.GrabFrame | None = None,
    refresh: bool = False,
    dry_run: bool = False,
    art: Iterable[str] = SEASON_ART,
    on_outcome: Callable[[Outcome], None] | None = None,
) -> list[Outcome]:
    """Give every target the files it lacks. One failure never stops the run.

    ``fetch_file`` is the mirror and is consulted first for every name: the bytes
    Jellyfin saved are the exact image it served, so reusing them costs no quota
    and cannot drift from what the tile used to show. ``art`` is only ever the
    list a title is filled from; a season and an episode have one file each.

    ``grab_frame`` is the last resort for an episode and is called only when the
    mirror had no still for it: a frame of the video itself beats a blank tile,
    never a still. A ``None`` reader is a source that is switched off - no TMDB
    key, say - and leaves the names it would have covered simply absent.

    ``on_outcome`` is told each outcome as it is reached, which is what lets a long
    backfill print its progress instead of going silent until the end.
    """
    outcomes: list[Outcome] = []
    for target in chosen:
        outcome = _one(
            target,
            fetch_json=fetch_json,
            fetch_bytes=fetch_bytes,
            fetch_file=fetch_file,
            grab_frame=grab_frame,
            refresh=refresh,
            dry_run=dry_run,
            art=art,
        )
        outcomes.append(outcome)
        if on_outcome is not None:
            on_outcome(outcome)
    return outcomes


def _one(
    target: Target,
    *,
    fetch_json: FetchJson | None,
    fetch_bytes: FetchBytes | None,
    fetch_file: FetchFile | None,
    grab_frame: thumbs.GrabFrame | None,
    refresh: bool,
    dry_run: bool,
    art: Iterable[str],
) -> Outcome:
    names = art_names(target, art)
    present = {name for name in names if _has_bytes(target.folder / name)}
    missing = [name for name in names if refresh or name not in present]
    from_frame = _from_frame(target, names, present, refresh=refresh)
    if from_frame:
        # A frame is a fallback, never a still: ask the mirror again, because a
        # real image it has gained since is the better answer for this tile.
        missing = [name for name in names if name in present]
    if not missing:
        return Outcome(target, KEPT, f"{_spoken(names)} already there")
    try:
        if target.stem:
            return _episode(
                target,
                missing,
                fetch_file=fetch_file,
                grab_frame=grab_frame,
                keep=from_frame,
                dry_run=dry_run,
            )
        if target.season is not None:
            return _season(
                target,
                missing,
                fetch_json=fetch_json,
                fetch_bytes=fetch_bytes,
                fetch_file=fetch_file,
                dry_run=dry_run,
            )
        return _title(
            target,
            missing,
            fetch_json=fetch_json,
            fetch_bytes=fetch_bytes,
            fetch_file=fetch_file,
            dry_run=dry_run,
        )
    except Exception as exc:  # noqa: BLE001 - one title must never stop the run
        return Outcome(target, FAILED, f"{type(exc).__name__}: {exc}")


def _from_frame(
    target: Target, names: Sequence[str], present: set[str], *, refresh: bool
) -> bool:
    """True when the thumb on disk is one this pass took from the video.

    The file says so itself (:func:`mediaforge.thumbs.is_frame`), which is what
    lets a still that appears later replace it while leaving every real still
    alone.
    """
    if not target.stem or refresh or not names or names[0] not in present:
        return False
    return thumbs.is_frame(target.folder / names[0])


def _episode(
    target: Target,
    missing: list[str],
    *,
    fetch_file: FetchFile | None,
    grab_frame: thumbs.GrabFrame | None,
    keep: bool,
    dry_run: bool,
) -> Outcome:
    name = target.stem + THUMB_SUFFIX
    restored, left = _mirror(target, missing, fetch_file)
    if restored:
        return _store(target, restored, left, dry_run=dry_run)
    if keep:
        return Outcome(target, KEPT, f"{name} is a frame of the episode and no still has appeared")
    if dry_run:
        return Outcome(target, WOULD_WRITE, f"would take a frame of {target.name} for {name}")
    if grab_frame is None:
        return Outcome(target, NO_ART, "the image mirror holds no thumbnail for this episode")
    if target.video is None:
        return Outcome(target, NO_ART, "the episode names no video file to take a frame of")
    shot = grab_frame(target.video)
    if isinstance(shot, thumbs.Refusal):
        return Outcome(target, NO_ART, f"{name}: {shot.reason}")
    return _store(
        target,
        {name: (shot.data, FRAME)},
        [],
        dry_run=False,
        reason=f"({shot.describe()})",
    )


def _title(
    target: Target,
    missing: list[str],
    *,
    fetch_json: FetchJson | None,
    fetch_bytes: FetchBytes | None,
    fetch_file: FetchFile | None,
    dry_run: bool,
) -> Outcome:
    restored, left = _mirror(target, missing, fetch_file)
    if not left:
        return _store(target, restored, left, dry_run=dry_run)
    if fetch_json is None or fetch_bytes is None:
        return _store(
            target,
            restored,
            left,
            dry_run=dry_run,
            refused={name: "no TMDB key, so the image mirror is the only source" for name in left},
        )
    entry, how = _entry(target, fetch_json)
    if entry is None:
        return _store(
            target,
            restored,
            left,
            dry_run=dry_run,
            failure=NO_MATCH,
            refused={"": "TMDB has no series or film matching the name"},
        )
    label = describe(entry)
    offers = _offers(entry, fetch_json, film=target.film)
    refused: dict[str, str] = {}
    for name in list(left):
        if name not in TMDB_NAMES:
            continue
        if name not in offers:
            refused[name] = f"{label} has no {name.split('.')[0]} on TMDB"
            continue
        url = offers[name][0]
        if dry_run:
            restored[name] = (b"", TMDB)
            left.remove(name)
            continue
        data = fetch_bytes(url)
        if not _looks_ok(name, data):
            refused[name] = f"{label}: TMDB did not answer the {name} with a JPEG"
            continue
        restored[name] = (data, TMDB)
        left.remove(name)
    return _store(
        target,
        restored,
        left,
        dry_run=dry_run,
        reason=f"({how})",
        refused=refused,
    )


def _season(
    target: Target,
    missing: list[str],
    *,
    fetch_json: FetchJson | None,
    fetch_bytes: FetchBytes | None,
    fetch_file: FetchFile | None,
    dry_run: bool,
) -> Outcome:
    restored, left = _mirror(target, missing, fetch_file)
    if not left:
        return _store(target, restored, left, dry_run=dry_run)
    if fetch_json is None or fetch_bytes is None:
        return _store(
            target,
            restored,
            left,
            dry_run=dry_run,
            refused={name: "no TMDB key, so the image mirror is the only source" for name in left},
        )
    url, why = _season_poster(target, fetch_json)
    if url is None:
        return _store(target, restored, left, dry_run=dry_run, refused={POSTER_NAME: why})
    refused: dict[str, str] = {}
    for name in list(left):
        if dry_run:
            restored[name] = (b"", TMDB)
            left.remove(name)
            continue
        data = fetch_bytes(url)
        if not _looks_ok(name, data):
            refused[name] = f"{why}: TMDB did not answer with a JPEG"
            continue
        restored[name] = (data, TMDB)
        left.remove(name)
    return _store(target, restored, left, dry_run=dry_run, reason=f"({why})", refused=refused)


def _store(
    target: Target,
    restored: dict[str, tuple[bytes, str]],
    left: list[str],
    *,
    dry_run: bool,
    reason: str = "",
    refused: Mapping[str, str] | None = None,
    failure: str = NO_ART,
) -> Outcome:
    if not dry_run:
        for name, (data, _source) in restored.items():
            fsutil.atomic_write_bytes(target.folder / name, data)
    files = tuple((name, source) for name, (_data, source) in restored.items())
    required = art_names(target)[0]
    said = refused or {}
    if not files:
        if fsutil.is_file(target.folder / required):
            detail = f"{required} is already there"
            if left:
                detail += f"; no image for {_spoken(left)}"
            return Outcome(target, KEPT, detail)
        detail = said.get(required) or said.get("") or f"nothing to write for {_spoken(left)}"
        return Outcome(target, failure, detail)
    detail = f"wrote {', '.join(name for name, _ in files)}"
    if left:
        detail += f"; no image for {_spoken(left)}"
        if said.get(required):
            detail += f": {said[required]}"
        elif reason:
            detail += f" {reason}"
        if required in left:
            return Outcome(target, failure, detail, files)
    elif reason:
        detail += f" {reason}"
    return Outcome(target, WOULD_WRITE if dry_run else WROTE, detail, files)


def _mirror(
    target: Target, missing: Iterable[str], fetch_file: FetchFile | None
) -> tuple[dict[str, tuple[bytes, str]], list[str]]:
    """Bytes the mirror holds for each name, and the names it does not.

    The mirror is Jellyfin's own metadata folder, where every item's **Primary**
    image is stored under one name - ``poster.jpg`` - whatever kind the item is
    (measured 2026-12-10: an episode's folder holds only ``poster.jpg``). The
    clone names that same image ``<video stem>-thumb.jpg``, so it is asked for
    the source name and written under the destination one.
    """
    restored: dict[str, tuple[bytes, str]] = {}
    left: list[str] = []
    for name in missing:
        source = POSTER_NAME if target.stem else name
        data = fetch_file(target.item_id, source) if fetch_file and target.item_id else None
        if data and _looks_ok(name, data):
            restored[name] = (data, MIRROR)
        else:
            left.append(name)
    return restored, left


def _spoken(names: Iterable[str]) -> str:
    listed = list(names)
    if len(listed) <= 1:
        return "".join(listed)
    return ", ".join(listed[:-1]) + " and " + listed[-1]


def _looks_ok(name: str, data: bytes) -> bool:
    if name.lower().endswith(".png"):
        return data[:8] == b"\x89PNG\r\n\x1a\n"
    return looks_like_image(data)


def _entry(
    target: Target, fetch_json: FetchJson
) -> tuple[Mapping[str, Any] | None, str]:
    """The title itself, from the id media-forge holds or the name ladder."""
    if target.tmdb:
        kind = "movie" if target.film else "tv"
        entry = dict(fetch_json(f"/{kind}/{target.tmdb}", {}))
        entry["id"] = target.tmdb
        entry.setdefault("media_type", kind)
        return entry, f"mediaforge's tmdb {kind} {target.tmdb}"
    title, year = split_year(target.folder.name)
    entry, query = resolve(fetch_json, title=title, year=year)
    if entry is None:
        return None, ""
    return entry, f"via {query!r}"


def _offers(
    entry: Mapping[str, Any], fetch_json: FetchJson, *, film: bool
) -> dict[str, tuple[str, str]]:
    """One TMDB address per image a title may take from the network."""
    found: dict[str, tuple[str, str]] = {}
    poster = str(entry.get("poster_path") or "").strip()
    if poster:
        found[POSTER_NAME] = (IMAGE_URL.format(path=poster), "poster")
    backdrop = str(entry.get("backdrop_path") or "").strip()
    if backdrop:
        found[BACKDROP_NAME] = (BACKDROP_URL.format(path=backdrop), "backdrop")
    logo = _logo(entry, fetch_json, film=film)
    if logo:
        found[LOGO_NAME] = (LOGO_URL.format(path=logo), "logo")
    return found


def _logo(entry: Mapping[str, Any], fetch_json: FetchJson, *, film: bool) -> str:
    """The best logo TMDB lists for a title, English first, or ``''``.

    A logo is a separate asset with its own ids, so it takes one more request
    than the poster and the backdrop do. It is the one optional name: a failed
    or refused request leaves the tile with a poster and no logo rather than
    failing the title over a picture the library can do without.
    """
    kind = "movie" if film else "tv"
    try:
        payload = fetch_json(
            f"/{kind}/{entry['id']}/images", {"include_image_language": "en,null"}
        )
    except Exception:  # noqa: BLE001 - a missing logo is not a failed title
        return ""
    logos = [row for row in payload.get("logos") or [] if str(row.get("file_path") or "")]
    if not logos:
        return ""
    order = {"en": 0, None: 1}

    def rank(row: Mapping[str, Any]) -> tuple[int, float]:
        try:
            votes = float(row.get("vote_average") or 0.0)
        except (TypeError, ValueError):
            votes = 0.0
        return order.get(row.get("iso_639_1"), 2), -votes

    return str(min(logos, key=rank)["file_path"])


def _season_poster(target: Target, fetch_json: FetchJson) -> tuple[str | None, str]:
    """The address of one season's own poster on TMDB, and how it was chosen."""
    if target.film:
        return None, "the show resolved as a film, and a film has no seasons on TMDB"
    title, year = split_year(target.folder.parent.name)
    if target.series_tmdb:
        show = fetch_json(f"/tv/{target.series_tmdb}", {})
        how = f"tmdb show {target.series_tmdb} from the layout"
    else:
        entry, query = resolve(fetch_json, title=title, year=year, kinds=TV_ONLY)
        if entry is None:
            return None, "TMDB has no tv series matching the folder name"
        show = fetch_json(f"/tv/{entry['id']}", {})
        how = f"tmdb show {entry['id']} by {query!r}"
    label = describe({**show, "media_type": "tv"})
    number, season, why = choose_season(
        show, title=title, year=year, index=target.season or 0, trusted=bool(target.series_tmdb)
    )
    if number is None or season is None:
        return None, f"{label}: {why} ({how})"
    where = f"{label} season {number} ({air_year(season) or '?'})"
    remote = str(season.get("poster_path") or "").strip()
    if not remote:
        return None, f"{where} has no poster on TMDB ({how})"
    if remote == str(show.get("poster_path") or "").strip():
        return None, f"{where} only has the show's own poster on TMDB ({how})"
    return IMAGE_URL.format(path=remote), f"{where} ({how})"


def seasons_of(show: Mapping[str, Any]) -> dict[int, Mapping[str, Any]]:
    found: dict[int, Mapping[str, Any]] = {}
    for row in show.get("seasons") or []:
        number = row.get("season_number")
        if isinstance(number, int):
            found[number] = row
    return found


def air_year(season: Mapping[str, Any]) -> int | None:
    date = str(season.get("air_date") or "")
    return int(date[:4]) if date[:4].isdigit() else None


def choose_season(
    show: Mapping[str, Any], *, title: str, year: str, index: int, trusted: bool
) -> tuple[int | None, Mapping[str, Any] | None, str]:
    """Which season of ``show`` holds the folder, and how it was decided.

    Returns the season's number and row, plus one phrase explaining the choice -
    or ``None, None`` and the reason it was refused, which is what the command
    prints for a tile it leaves blank.

    A parent the server resolved is authoritative: the item's own number is the
    season, and a show whose TMDB season list stops earlier comes back empty
    rather than borrowing a neighbour's art - measured 2026-12-09: TMDB files
    Jujutsu Kaisen, Blue Lock and My Hero Academia: Vigilantes as one season, so
    their ``Season 02`` has no art of its own.

    An arc folder has no trustworthy number - media-forge numbers it
    ``Season 01`` whatever the show calls it - so the choice is made from the
    folder's own name, in the order that refuses to guess:

    * the season TMDB *names* after the folder's distinctive words,
      which is what separates "Mugen Train Arc" from "Entertainment District
      Arc" when both aired in 2021;
    * else the season number the folder claims ("Haikyu!! 4 Part 2" is season 4)
      - and if TMDB does not list that season, nothing at all: a show with one
      TMDB season must not lend it to a folder that says 2;
    * else the season that started in the folder's year, within
      :data:`YEAR_SLACK`.

    Every branch ends in a refusal rather than a season that is merely nearby: a
    wrong season's art is worse than a blank tile.
    """
    seasons = seasons_of(show)
    if trusted:
        if index in seasons:
            return index, seasons[index], "the server's own season number"
        return None, None, f"TMDB lists no season {index} for this show"
    show_words = frozenset(words(show.get("name")))
    distinctive = {
        word for word in words(title) if not word.isdigit() and word not in show_words
    } - SEASON_STOP_TOKENS
    shared = {
        number: len(distinctive & frozenset(words(season.get("name"))))
        for number, season in seasons.items()
        if number >= 1
    }
    named = [number for number, count in shared.items() if count]
    if named:
        number = max(named, key=lambda item: (shared[item], air_year(seasons[item]) or 0, item))
        return number, seasons[number], "the season TMDB names after the folder"
    claimed = season_ordinal(title)
    if claimed is not None:
        if claimed in seasons:
            return claimed, seasons[claimed], "the season number the folder claims"
        return None, None, f"the folder names season {claimed} and TMDB has none"
    chosen = _nearest_by_year(seasons, year=year)
    if chosen is None:
        return None, None, f"no season of this show began in {year or 'an unknown year'}"
    number, season = chosen
    return number, season, "the season that began in the folder's year"


def season_ordinal(title: str) -> int | None:
    """The season number a folder name claims, or ``None`` when it claims none.

    ``'Haikyu!! 4 Part 2'`` claims 4. A number straight after ``part`` belongs to
    that phrase and never to the show's season - ``'Attack on Titan - The Final
    Season Part 2'`` claims nothing, which is how it reaches the season TMDB
    calls "The Final Season" instead of season 2.
    """
    spoken = words(title)
    for position, word in enumerate(spoken):
        if not word.isdigit() or (position and spoken[position - 1] == "part"):
            continue
        number = int(word)
        if 1 <= number <= MAX_SEASON_NUMBER:
            return number
    return None


def _nearest_by_year(
    seasons: Mapping[int, Mapping[str, Any]], *, year: str
) -> tuple[int, Mapping[str, Any]] | None:
    if not year.isdigit():
        return None
    folder_year = int(year)
    usable: list[tuple[int, int, Mapping[str, Any]]] = []
    for number, season in seasons.items():
        started = air_year(season)
        if number < 1 or started is None or abs(started - folder_year) > YEAR_SLACK:
            continue
        usable.append((started, number, season))
    if not usable:
        return None
    started, number, season = max(usable, key=lambda row: (row[0], row[1]))
    return number, season


def _has_bytes(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def looks_like_image(data: bytes) -> bool:
    """A JPEG, and nothing else: an error page is never saved as a poster."""
    return data[:3] == b"\xff\xd8\xff"


def describe(entry: Mapping[str, Any]) -> str:
    kind = str(entry.get("media_type") or "?")
    name = str(entry.get("name") or entry.get("title") or "").strip()
    date = str(entry.get("first_air_date") or entry.get("release_date") or "")
    year = f" {date[:4]}" if date[:4].isdigit() else ""
    return f"tmdb {kind} {name!r}{year}"


def tmdb_client(api_key: str, timeout_s: float = 15.0) -> FetchJson:
    """The reader this command uses. English on purpose: a folder name written in
    English must not be matched against an Italian translation of the same show."""

    def fetch(path: str, params: Mapping[str, str]) -> Mapping[str, Any]:
        return anime_map.tmdb_get(
            api_key, path, params=params, language="en-US", timeout_s=timeout_s
        )

    return fetch


def fetch_image(url: str, *, timeout_s: float = 30.0) -> bytes:
    """One image as the bytes its file name claims.

    ``image.tmdb.org`` negotiates the format, and it answers WebP for a request
    that advertises it - measured 2026-12-09: the same URL gave 240123 bytes of
    JPEG for ``image/jpeg`` and 179368 bytes of RIFF/WebP for
    ``image/jpeg,image/png,image/webp``. Both were saved as ``poster.jpg`` and
    only one of them is a JPEG, so the request asks for one format and the
    caller checks the bytes it got. A logo is a ``.png`` on TMDB and is asked
    for as one; everything else is a JPEG.
    """
    request = urllib.request.Request(url)
    request.add_header("Accept", "image/png" if url.lower().endswith(".png") else "image/jpeg")
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            return response.read()
    except urllib.error.URLError as exc:
        raise OSError(f"{url}: {exc}") from exc


def mirror_reader(roots: Iterable[Path]) -> FetchFile:
    """A reader over Jellyfin's own ``metadata/library`` trees, in order.

    The server keeps every image it fetched under ``<root>/<id[:2]>/<id>/``, so
    an item id is the only key needed and a copy of that tree - a volume shadow
    copy, a backup - is a complete, offline source of exactly the bytes the tile
    used to show. The first root that holds the file answers; a root that has
    gone away (an expired shadow copy) is simply skipped, which is why a run
    after one has rolled over still succeeds, with TMDB for what it must.
    """

    def read(item_id: str, name: str) -> bytes | None:
        if not item_id:
            return None
        for root in roots:
            candidate = Path(root) / item_id[:2] / item_id / name
            try:
                if candidate.is_file():
                    return candidate.read_bytes()
            except OSError:
                continue
        return None

    return read


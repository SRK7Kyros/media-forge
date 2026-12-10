"""Derive every multi-release anime layout from the snapshot's own episode offsets.

The authority is split on purpose, and the split is the whole point:

* **TMDB owns the structure.**  One library tile is one TMDB show; its seasons and
  their episode counts are TMDB's, and nothing here adds, removes, merges or
  re-splits one.  A release whose window would run past the last listed episode is
  a reported placement failure against a fixed structure.
* **The AniBridge snapshot owns the offset.**  A provider numbers a folder's
  episodes from 1; the metadata provider's numbering continues across the whole
  show.  Which TMDB episode a folder's first file becomes is a *lookup*
  (``mal:48583 -> tmdb_show:1429:s4 "1-12": "17-28"``), never arithmetic fitted to
  air dates: the two numberings disagree on every second cour, and a wrong fit
  moves hundreds of episodes silently.  :mod:`mediaforge.anibridge` reads the
  pinned file; this module decides what a failed lookup means.
* **MAL owns identity.**  The id comes from the downloader's page payload, never
  from a name (:mod:`mediaforge.anime_identity`), and Jikan says what kind of
  release it is, how many episodes it published and when it aired.  The aired
  window is used to *verify* a placement, and to place a folder whose snapshot
  edges name only TVDB - never to invent one.

A *tile group* is every release the snapshot places in the same ``tmdb_show``.
A release that reaches a different show is a different tile: Dragon Ball, DBZ,
DBGT, DBS and Daima stay five tiles, and a film stays its own item because the
snapshot files it as ``tmdb_movie``.  Within a group the earliest release is the
tile's root; the rest carry ``merge_into`` the root, which is what removes their
own library entry (:mod:`mediaforge.naming.derived`).  A film has no window to
state, so it is recorded in the document's ``films`` list instead
(:mod:`mediaforge.naming.films`): one file, exactly one TMDB film id, no season
of any show.

Everything either resolves or is reported: no snapshot entry, no TMDB target, a
window the snapshot's own widths contradict, two folders claiming one window.
Nothing is placed by resemblance, and a second run on unchanged inputs produces
the same bytes.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Protocol

from .anibridge import Edge, EdgeError, Node, Snapshot, Window, name_of
from .anime_map import render
from .jikan import Facts, Relation
from .naming.films import FilmRecord
from .title_match import MIN_SCORE, title_score
from .tmdb_structure import Episode, Show
from .tvdb_specials import EMPTY as NO_SPECIALS
from .tvdb_specials import Table as SpecialsTable

logger = logging.getLogger(__name__)

#: A release may start on the provider's episode for the previous/next day: the
#: two databases disagree by a timezone, never by a week.
TOLERANCE_DAYS = 3
GENERATOR = (
    "mediaforge anime-layout: MAL identity, the pinned AniBridge mapping snapshot "
    "and TMDB season structure (docs/derived-layouts.md)"
)


class Structure(Protocol):
    """What the derivation needs from TMDB: read one show's structure."""

    def show(self, show_id: int) -> Show: ...


@dataclass(frozen=True, slots=True)
class Release:
    """One source folder, as the downloader's page and the filesystem describe it.

    ``facts`` is what MAL states, and it is absent when the downloader's page
    states no MAL id for the title (MAL files it as one entry, AniList as two).
    Then ``anilist_id`` is the identity, and only the snapshot can place the
    folder: there is no MAL entry to read a type, an air date or a relation from,
    and pretending otherwise would be inventing data.
    """

    folder: str
    facts: Facts | None
    ordinary: int
    labels: tuple[int, ...] = ()
    specials: tuple[str, ...] = ()
    source_id: str | None = None
    proof: str | None = None
    anilist_id: int | None = None

    @property
    def mal_id(self) -> int | None:
        return None if self.facts is None else self.facts.mal_id

    @property
    def key(self) -> str:
        """The snapshot key: ``mal:<id>``, or ``anilist:<id>`` without one."""
        if self.mal_id is not None:
            return f"mal:{self.mal_id}"
        return f"anilist:{self.anilist_id}"

    @property
    def named(self) -> str:
        return name_of(self.key)

    @property
    def aired_from(self) -> date | None:
        return None if self.facts is None else self.facts.aired_from

    @property
    def aired_to(self) -> date | None:
        return None if self.facts is None else self.facts.aired_to

    @property
    def relations(self) -> tuple[Relation, ...]:
        return () if self.facts is None else self.facts.relations

    @property
    def kind(self) -> str:
        return (self.facts.type if self.facts is not None else None) or "unknown"


@dataclass(frozen=True, slots=True)
class Row:
    """One line of the report: what happened to one source folder."""

    folder: str
    mal_id: int | None
    files: int
    status: str
    detail: str
    base: int | None = None
    where: str | None = None
    tmdb: int | None = None
    season: int | None = None
    evidence: str | None = None
    source_id: str | None = None
    proof: str | None = None
    anilist_id: int | None = None
    reason: str | None = None

    @property
    def identity(self) -> str | None:
        """The key this row was placed by, when it was not a MAL id."""
        if self.mal_id is not None:
            return f"mal:{self.mal_id}"
        if self.anilist_id is not None:
            return f"anilist:{self.anilist_id}"
        return None


@dataclass(frozen=True, slots=True)
class Placement:
    """Where one folder's files land, and what said so."""

    show: Show
    window: Window
    evidence: str = "snapshot"


@dataclass(frozen=True, slots=True)
class Member:
    release: Release
    base: int
    window: Window
    position: int = 0
    evidence: str = "snapshot"


@dataclass(frozen=True, slots=True)
class Tile:
    show: Show
    members: tuple[Member, ...]

    @property
    def root(self) -> Member:
        return self.members[0]

    @property
    def chain(self) -> tuple[int, ...]:
        """The MAL ids this tile holds, in order; an AniList-only folder has none."""
        return tuple(
            mal for mal in (member.release.mal_id for member in self.members) if mal is not None
        )


@dataclass(frozen=True, slots=True)
class Layout:
    tiles: tuple[Tile, ...]
    rows: tuple[Row, ...]
    snapshot: dict[str, object]
    films: tuple[FilmRecord, ...] = ()

    @property
    def entries(self) -> tuple[dict[str, object], ...]:
        return tuple(_entry(tile, member) for tile in self.tiles for member in tile.members)

    @property
    def refusals(self) -> tuple[Row, ...]:
        return tuple(row for row in self.rows if row.status == "refused")


def _label(show: Show, base: int) -> str:
    if base < 0 or base >= show.total:
        return f"position {base}"
    return show.episodes[base].label


def _span(show: Show, base: int, files: int) -> str:
    if files <= 1:
        return _label(show, base)
    return f"{_label(show, base)}-{_label(show, base + files - 1)}"


def _contiguous(labels: Sequence[int]) -> tuple[int, ...]:
    """The labels ascending, or an :class:`EdgeError` naming the gap."""
    ordered = tuple(sorted(labels))
    if not ordered:
        raise EdgeError("the folder holds no ordinary episode")
    if ordered != tuple(range(ordered[0], ordered[0] + len(ordered))):
        missing = len(set(range(ordered[0], ordered[-1] + 1)) - set(ordered))
        raise EdgeError(
            f"the folder's labels are not contiguous from {ordered[0]} "
            f"({len(ordered)} files, {missing} missing)"
        )
    return ordered


def _air_contradiction(
    show: Show,
    base: int,
    files: int,
    release: Release,
    *,
    tolerance: int,
    check_end: bool = True,
) -> str | None:
    """Why TMDB's own air dates refuse this window, or ``None`` when they agree.

    A placement is a claim about *which* episodes a folder holds, so TMDB's air
    dates for those episodes must be the dates MAL states for the release.  This
    is what catches a snapshot edge that names the right width in the wrong
    season: ``mal:35972`` maps onto TMDB ``s5`` (51 episodes, so the width check
    passes) although the release aired in 2018, which TMDB files in ``s8``.

    The *start* date is the identity signal and is always required.  The last
    date is only checked where the mapping itself is derived from ordinals: a
    broadcast calendar can move a finale by a week or more without the folder
    holding different episodes (Dragon Ball's TMDB finale airs seven days after
    MAL states).  A missing air date verifies nothing and never refuses.
    """
    last = base + files - 1
    if files < 1 or base < 0 or last >= show.total:
        return None
    pairs = [("starts", show.episodes[base].air, release.aired_from)]
    if check_end:
        pairs.append(("ends", show.episodes[last].air, release.aired_to))
    for which, aired, stated in pairs:
        if aired is None or stated is None:
            continue
        if abs((aired - stated).days) > tolerance:
            return (
                f"it {which} on {aired.isoformat()} in TMDB {show.id}, but MAL "
                f"states {stated.isoformat()} ({abs((aired - stated).days)} days apart)"
            )
    return None


def _continuation_window(
    node: Node,
    show: Show,
    release: Release,
    members: Sequence[Member],
    *,
    tolerance: int,
) -> Window:
    """Place a folder the snapshot numbers in a season TMDB has flattened away.

    TMDB sometimes keeps one continuous season where MAL and TVDB both publish a
    second cour: ``My Hero Academia: Vigilantes`` is TMDB season 1, episodes 1-26,
    while the snapshot says the 2026 release is ``tmdb_show:280110:s2``.  The
    season number is then the only part of the edge that cannot be expressed - the
    episodes are already there, as 14-26.

    It is admitted only on an anchored, verified window: exactly one TMDB show and
    no film, every TMDB edge of the entry naming a season this show does not list,
    one edge whose source range is exactly this folder's labels at stride one, the
    releases already placed on that show forming a contiguous block from episode
    1, room for this folder directly after it, and the first episode there airing
    on MAL's own start date.  Anything else is a refusal, not an append.
    """
    edges = [
        edge
        for edge in node.edges
        if edge.namespace == "tmdb_show" and edge.subject == show.id
    ]
    if not edges:
        raise EdgeError(f"the snapshot names no TMDB {show.id} edge for {release.named}")
    known = dict(show.seasons)
    present = sorted({edge.season for edge in edges if edge.season in known})
    if present:
        raise EdgeError(
            f"its snapshot edge names TMDB {show.id} S{present[0]:02d}, which TMDB does list"
        )
    ordered = _contiguous(release.labels)
    covering = [
        edge
        for edge in edges
        if edge.piece.covers(ordered[0]) and edge.piece.covers(ordered[-1])
    ]
    if len(covering) != 1:
        raise EdgeError(
            f"{len(covering)} snapshot edges of {release.named} cover its labels"
        )
    edge = covering[0]
    if edge.piece.stride != 1 or edge.piece.width != len(ordered):
        raise EdgeError(
            f"{edge.label} does not map this folder's {len(ordered)} labels one to one"
        )
    if not members:
        raise EdgeError(f"no other release of TMDB {show.id} is placed to anchor the window")
    spans = sorted(
        (member.base, member.base + member.release.ordinary - 1) for member in members
    )
    if spans[0][0] != 0:
        raise EdgeError(f"the placed releases of TMDB {show.id} do not start at episode 1")
    end = spans[0][1]
    for low, high in spans[1:]:
        if low != end + 1:
            raise EdgeError(f"the placed releases of TMDB {show.id} are not contiguous")
        end = high
    base = end + 1
    if base + len(ordered) > show.total:
        raise EdgeError(
            f"TMDB {show.id} holds {show.total - base} episode(s) after the placed "
            f"releases and this folder has {len(ordered)}"
        )
    mismatch = _air_contradiction(
        show, base, len(ordered), release, tolerance=tolerance, check_end=False
    )
    if mismatch is not None:
        raise EdgeError(f"{edge.label}: {mismatch}")
    first = show.episodes[base]
    return Window(
        show=show.id,
        season=first.season,
        first=ordered[0],
        last=ordered[-1],
        base=base,
        edge=(
            f"{edge.label} -> TMDB {show.id} S{first.season:02d}E{first.number:02d} "
            f"(the snapshot's S{edge.season:02d} does not exist in TMDB; the "
            f"episodes continue after {end + 1} placed ones)"
        ),
    )


def _read_show(
    show_id: int,
    shows: dict[int, Show],
    load: Callable[[int], Show],
    failures: list[str],
) -> Show | None:
    if show_id in shows:
        return shows[show_id]
    try:
        show = load(show_id)
    except Exception as exc:  # noqa: BLE001 - an unreadable structure is one failure
        failures.append(f"TMDB {show_id} unreadable: {exc}")
        return None
    shows[show_id] = show
    return show


def _tvdb_subject(
    release: Release, node: Node, releases: Sequence[Release], snapshot: Snapshot
) -> tuple[int, tuple[int, ...]] | None:
    """The TVDB show this entry shares with a sibling that names a TMDB show.

    The snapshot's TVDB side is the only thing left when an entry's TMDB side is
    absent or contradicts itself: a run of MAL entries that all map onto one
    ``tvdb_show`` is one show, and the sibling that *does* name a ``tmdb_show``
    says which library show that is.  Two TVDB shows pointing at different TMDB
    shows are ambiguous and answer ``None``.
    """
    found: list[tuple[int, tuple[int, ...]]] = []
    for subject in node.tvdb:
        shows: list[int] = []
        for other in releases:
            if other.key == release.key:
                continue
            other_node = snapshot.node(other.key)
            if other_node is None or subject not in other_node.tvdb:
                continue
            for show_id in other_node.shows:
                if show_id not in shows:
                    shows.append(show_id)
        if shows:
            found.append((subject, tuple(shows)))
    if len(found) != 1:
        return None
    return found[0]


def _ordinal_window(
    node: Node,
    subject: int,
    show: Show,
    release: Release,
    *,
    tolerance: int,
) -> Window:
    """Place a folder its own TMDB edges cannot, by the shared TVDB show's ordinals.

    This is a *lookup substitution*, admitted only when every check agrees: the
    folder's labels are contiguous, each is covered by exactly one TVDB season
    edge, every used TVDB season has the same episode count as the TMDB season at
    that ordinal, the resolved TMDB episodes run consecutively, and TMDB's own air
    dates at both ends match the aired window MAL states.  A single disagreement
    refuses the folder - it never lands somewhere plausible.
    """
    ordered = _contiguous(release.labels)
    edges = [
        edge for edge in node.edges if edge.namespace == "tvdb_show" and edge.subject == subject
    ]
    usable = [edge for edge in edges if edge.season >= 1 and not edge.piece.unmapped]
    if not usable:
        raise EdgeError(f"the snapshot's TVDB edges for {release.named} name no season")

    counts = dict(show.seasons)
    used: dict[int, Edge] = {}
    targets: list[tuple[int, int]] = []
    for label in ordered:
        covering = [edge for edge in usable if edge.piece.covers(label)]
        if len(covering) != 1:
            raise EdgeError(
                f"label {label} is covered by {len(covering)} TVDB seasons of "
                f"tvdb_show:{subject}: the snapshot contradicts itself"
            )
        edge = covering[0]
        if edge.piece.stride != 1:
            raise EdgeError(f"{edge.label}: a merged file is not one episode")
        try:
            target = edge.piece.target(label)
        except EdgeError as exc:
            raise EdgeError(f"{edge.label}: {exc}") from exc
        used[edge.season] = edge
        targets.append((edge.season, target))

    for season, edge in sorted(used.items()):
        width = edge.piece.target_width
        if counts.get(season) != width:
            raise EdgeError(
                f"tvdb_show:{subject}:s{season} targets {width} episodes and TMDB "
                f"{show.id} holds {counts.get(season, 0)} in S{season:02d}"
            )
    index = {(episode.season, episode.number): spot for spot, episode in enumerate(show.episodes)}
    try:
        spots = [index[pair] for pair in targets]
    except KeyError as missing:
        season, number = missing.args[0]
        raise EdgeError(
            f"TMDB {show.id} has no S{season:02d}E{number:02d}, which the TVDB "
            f"ordinals of tvdb_show:{subject} name"
        ) from None
    if spots != list(range(spots[0], spots[0] + len(spots))):
        raise EdgeError(f"the TVDB ordinals do not land on consecutive TMDB episodes of {show.id}")

    first_air = show.episodes[spots[0]].air
    last_air = show.episodes[spots[-1]].air
    if release.aired_from is not None and first_air is not None:
        if abs((first_air - release.aired_from).days) > tolerance:
            raise EdgeError(
                f"the TVDB ordinals start on {first_air.isoformat()}, not on MAL's "
                f"first air date {release.aired_from.isoformat()}"
            )
    if release.aired_to is not None and last_air is not None:
        if abs((last_air - release.aired_to).days) > tolerance:
            raise EdgeError(
                f"the TVDB ordinals end on {last_air.isoformat()}, not on MAL's "
                f"last air date {release.aired_to.isoformat()}"
            )
    seasons = sorted(used)
    return Window(
        show=show.id,
        season=seasons[0],
        first=ordered[0],
        last=ordered[-1],
        base=spots[0],
        edge=(
            f"tvdb_show:{subject} s{seasons[0]}-s{seasons[-1]} "
            f"{ordered[0]}-{ordered[-1]} -> ordinal"
        ),
    )


def _special(release: Release, node: Node | None) -> str:
    """Why a release is not a window in a season list, with its snapshot evidence."""
    kind = (
        f"MAL type {release.kind}"
        if release.facts is not None
        else f"no MAL entry ({release.named})"
    )
    if node is not None:
        for edge in node.edges:
            if edge.namespace == "tmdb_show" and edge.season == 0:
                targets = edge.piece.targets
                where = f"S00E{targets[0][0]:02d}" if targets else "season 0"
                return (
                    f"{kind}: the snapshot files it in TMDB {edge.subject} "
                    f"{where} ({edge.label}), so it is an extra, not a season window"
                )
        if node.movies:
            films = ", ".join(str(movie) for movie in node.movies)
            return f"{kind}: the snapshot files it as TMDB film {films}"
    return f"{kind}: not a television season window"


def _film(release: Release, node: Node | None) -> FilmRecord | None:
    """The folder as one TMDB film, or ``None``: the shape and the identity agree.

    A film is not a season window, so it earns no entry - and a folder with no
    entry keeps the season layout, which a mixed library reads as a *Series* even
    though the item is a film (measured 2026-12-10, ``docs/anime-mixed-library.md``).
    Both halves of the rule are needed: **one** ordinary file, because a film is
    one video, and the snapshot filing it as **exactly one** TMDB film and in no
    season of any show, because the folder name decides nothing (three of the five
    real tiles carry no ``Movie``/``Film`` in their name).  An arc that a
    compilation film happens to share a name with names a ``tmdb_show`` edge too,
    and two film ids name no single item; both stay as they are.
    """
    if node is None or release.ordinary != 1:
        return None
    if len(node.movies) != 1 or node.shows:
        return None
    return FilmRecord(folder=release.folder, tmdb=node.movies[0])


#: The MAL relation kinds that make an entry part of a show's main chain.  A
#: side story, an alternate retelling or an omnibus is not one of them, and stays
#: where the snapshot files it.
MAIN_CHAIN = frozenset({"sequel", "prequel"})


@dataclass(frozen=True, slots=True)
class Special:
    """A folder the snapshot files in ``Season 00`` of exactly one TMDB show."""

    release: Release
    show_id: int
    edges: tuple[Edge, ...]


def _special_candidate(release: Release, node: Node | None) -> Special | None:
    """The season-0 folder whose place a main-chain relation may decide."""
    if node is None or node.movies:
        return None
    edges = tuple(edge for edge in node.edges if edge.namespace == "tmdb_show")
    if not edges or any(edge.season != 0 for edge in edges):
        return None
    shows = {edge.subject for edge in edges}
    if len(shows) != 1:
        return None
    return Special(release, shows.pop(), edges)


def _special_target(edges: Sequence[Edge], label: int) -> int | None:
    covering = [edge for edge in edges if edge.piece.covers(label)]
    if len(covering) != 1:
        return None
    try:
        return covering[0].piece.target(label)
    except EdgeError:
        return None


def _tvdb_id(node: Node | None, label: int, specials: SpecialsTable) -> int | None:
    """TheTVDB's id for one label, read at the coordinate the snapshot gives it.

    Missing is not a failure: the placement never depends on this table, and an
    episode without a TVDB id simply states its TMDB one.
    """
    if node is None:
        return None
    for edge in node.edges:
        if edge.namespace != "tvdb_show":
            continue
        if not edge.piece.covers(label):
            continue
        try:
            episode = edge.piece.target(label)
        except EdgeError:
            return None
        return specials.id_of(edge.subject, edge.season, episode)
    return None


def _predecessor(
    release: Release,
    show_id: int,
    placed: dict[str, Placement],
    by_folder: dict[str, Release],
) -> str | None:
    """The placed folder this one continues, by a main-chain relation.

    Read in both directions: Jikan publishes the edge on both entries, and a
    snapshot in which only one side answered must still be usable.
    """
    candidates: list[tuple[int, str]] = []
    for folder, placement in placed.items():
        if placement.show.id != show_id or folder == release.folder:
            continue
        other = by_folder[folder]
        if _continues(release, other) or _continues(other, release):
            candidates.append((placement.window.base, folder))
    if not candidates:
        return None
    return max(candidates)[1]


def _continues(release: Release, other: Release) -> bool:
    """Whether ``release`` states a sequel/prequel relation to ``other``."""
    if other.mal_id is None:
        return False
    return any(
        relation.kind.casefold() in MAIN_CHAIN and relation.mal_id == other.mal_id
        for relation in release.relations
    )


def _block_predecessor(
    candidate: Special, appended: Mapping[str, tuple[int, int]]
) -> str | None:
    """The appended folder whose TMDB special is the one directly before this.

    A title MAL files as a single entry and AniList as two has no relation of its
    own to follow, but the snapshot still numbers its halves 36 and 37 of the same
    show.  Continuity of that block is the evidence, and ``_append_window`` still
    refuses the second half unless the first one ends the show's run.
    """
    if not candidate.release.labels:
        return None
    number = _special_target(candidate.edges, candidate.release.labels[0])
    if number is None or number < 2:
        return None
    for folder, (show_id, other) in appended.items():
        if show_id == candidate.show_id and other == number - 1:
            return folder
    return None


def _append_chain(
    candidates: Sequence[Special],
    placed: dict[str, Placement],
    shows: dict[int, Show],
    by_folder: dict[str, Release],
    snapshot: Snapshot,
    load: Callable[[int], Show],
    *,
    tolerance: int,
    specials: SpecialsTable,
) -> tuple[dict[str, Placement], list[Row], list[str]]:
    """Append a main-chain season-0 folder to the end of the season it continues.

    TMDB files a series' finale specials in ``Season 00`` even when they continue
    the story: ``Attack on Titan``'s Final Chapters are S00E36/E37, and 28
    episodes in S04.  Kyros's decision is that the lore's own continuation belongs
    at the end of the season it continues, so a folder that is a sequel or prequel
    of a release already placed on that show is numbered ``last + 1`` and its
    metadata comes from the special's own TMDB entry.

    A folder with no main-chain relation (a side story, an omnibus, a chibi short)
    stays where the snapshot files it, and a chain folder whose append cannot be
    made is a refusal - the tile needs it, so quietly leaving it out would be a
    silent hole.
    """
    added: dict[str, Placement] = {}
    rows: list[Row] = []
    failures: list[str] = []
    members: dict[int, list[Member]] = {}
    block: dict[str, tuple[int, int]] = {}
    for folder, placement in placed.items():
        members.setdefault(placement.show.id, []).append(
            Member(
                by_folder[folder],
                placement.window.base,
                placement.window,
                evidence=placement.evidence,
            )
        )

    for candidate in sorted(
        candidates,
        key=lambda item: (
            item.show_id,
            _special_target(item.edges, item.release.labels[0])
            if item.release.labels
            else 0,
            item.release.folder,
        ),
    ):
        release = candidate.release
        node = snapshot.node(release.key)
        stays = _special(release, node)
        show = _read_show(candidate.show_id, shows, load, failures)
        if show is None:
            rows.append(
                _special_row(
                    candidate, "refused", f"{stays}; TMDB {candidate.show_id} unreadable"
                )
            )
            continue
        predecessor = _predecessor(release, candidate.show_id, {**placed, **added}, by_folder)
        half = False
        if predecessor is None:
            predecessor = _block_predecessor(candidate, block)
            half = predecessor is not None
        if predecessor is None:
            rows.append(
                _special_row(
                    candidate,
                    "single",
                    f"{stays}; no sequel or prequel relation names a release of "
                    f"TMDB {show.id} that is already placed, so it stays in Specials",
                )
            )
            continue
        try:
            placement = _append_window(
                candidate,
                show,
                predecessor,
                members.get(show.id, ()),
                tolerance=tolerance,
                node=node,
                specials=specials,
                half=half,
            )
        except EdgeError as exc:
            rows.append(_special_row(candidate, "refused", f"{stays}; {exc}"))
            continue
        added[release.folder] = placement
        target = _special_target(candidate.edges, release.labels[0])
        if target is not None:
            block[release.folder] = (show.id, target)
        members.setdefault(show.id, []).append(
            Member(release, placement.window.base, placement.window, evidence="append")
        )
        shows[show.id] = placement.show
    return added, rows, failures


def _special_row(candidate: Special, status: str, detail: str) -> Row:
    release = candidate.release
    return Row(
        release.folder,
        release.mal_id,
        release.ordinary,
        status,
        detail,
        source_id=release.source_id,
        proof=release.proof,
    )


def _append_window(
    candidate: Special,
    show: Show,
    predecessor: str,
    members: Sequence[Member],
    *,
    tolerance: int,
    node: Node | None,
    specials: SpecialsTable,
    half: bool = False,
) -> Placement:
    """Number this folder's files after the season its predecessor ends in."""
    release = candidate.release
    labels = _contiguous(release.labels)
    if len(labels) != release.ordinary:
        raise EdgeError(
            f"the folder holds {release.ordinary} ordinary file(s) and its labels "
            f"are {len(labels)}"
        )
    last_member = max(members, key=lambda member: member.base + member.release.ordinary)
    if last_member.release.folder != predecessor:
        raise EdgeError(
            f"{predecessor!r} is not the last release placed on TMDB {show.id} "
            f"({last_member.release.folder!r} is), so an appended episode would "
            f"land inside the show's own run"
        )
    if last_member.base + last_member.release.ordinary != show.total:
        raise EdgeError(
            f"the placed releases of TMDB {show.id} stop at "
            f"{_label(show, last_member.base + last_member.release.ordinary - 1)}, "
            f"not at the end of its last season"
        )
    season = show.episodes[-1].season
    first = show.episodes[-1].number + 1
    metadata: list[object] = []
    for index, label in enumerate(labels):
        number = _special_target(candidate.edges, label)
        if number is None:
            raise EdgeError(f"the snapshot maps label {label} onto no single TMDB special")
        special = next(
            (episode for episode in show.specials if episode.number == number), None
        )
        if special is None:
            raise EdgeError(f"TMDB {show.id} lists no S00E{number:02d}, so the episode has no name")
        if not special.title:
            raise EdgeError(
                f"TMDB's S00E{number:02d} states no title, so the episode cannot be named"
            )
        if special.air is not None and release.aired_from is not None:
            apart = abs((special.air - release.aired_from).days)
            if apart > tolerance:
                raise EdgeError(
                    f"TMDB's S00E{number:02d} aired on {special.air.isoformat()} and MAL "
                    f"states {release.aired_from.isoformat()} ({apart} days apart)"
                )
        metadata.append(
            replace(
                special,
                season=season,
                number=first + index,
                air=special.air,
                tvdb=_tvdb_id(node, label, specials),
            )
        )
    widened = replace(show, episodes=show.episodes + tuple(metadata))
    base = show.total
    why = (
        "the second half of a block the snapshot numbers consecutively, "
        f"directly after {predecessor!r}"
        if half
        else "a main-chain continuation TMDB files in Season 00"
    )
    return Placement(
        show=widened,
        window=Window(
            show=show.id,
            season=season,
            first=labels[0],
            last=labels[-1],
            base=base,
            edge=(
                f"tmdb_show:{show.id}:s0 {candidate.edges[0].label} -> appended after "
                f"{_label(show, base - 1)} as {_span(widened, base, release.ordinary)} "
                f"({why})"
            ),
        ),
        evidence="append",
    )


def _entry(tile: Tile, member: Member) -> dict[str, object]:
    release = member.release
    show = tile.show
    last = member.base + release.ordinary - 1
    entry: dict[str, object] = {
        "folder": release.folder,
        "tmdb": show.id,
        "base": member.base,
        "files": release.ordinary,
        "seasons": [list(pair) for pair in show.seasons],
        "specials": list(release.specials),
    }
    if member.evidence == "append":
        entry["appended"] = [
            _appended_entry(episode)
            for episode in show.episodes[member.base : member.base + release.ordinary]
        ]
    elif member is tile.root:
        appended = [
            _appended_entry(episode)
            for other in tile.members
            if other.evidence == "append"
            for episode in show.episodes[
                other.base : other.base + other.release.ordinary
            ]
        ]
        if appended:
            entry["appended"] = appended
    if member.base != tile.root.base:
        entry["merge_into"] = tile.root.release.folder
    entry.update(
        {
            "mal": release.mal_id,
            "chain": list(tile.chain),
            "position": member.position,
            "first_episode": show.episodes[member.base].number,
            "last_episode": show.episodes[last].number if last < show.total else None,
            "evidence": member.evidence,
            "source": GENERATOR,
        }
    )
    if release.mal_id is None and release.anilist_id is not None:
        entry["anilist"] = release.anilist_id
    return entry


def _appended_entry(episode: Episode) -> dict[str, object]:
    """One appended episode as the derived document carries it."""
    item: dict[str, object] = {
        "season": episode.season,
        "episode": episode.number,
        "title": episode.title,
    }
    if episode.plot:
        item["plot"] = episode.plot
    if episode.air is not None:
        item["aired"] = episode.air.isoformat()
    if episode.runtime:
        item["runtime"] = episode.runtime
    if episode.tmdb:
        item["tmdb"] = episode.tmdb
    if episode.tvdb:
        item["tvdb"] = episode.tvdb
    return item


def derive(
    releases: Sequence[Release],
    snapshot: Snapshot,
    structure: Structure,
    *,
    tolerance: int = TOLERANCE_DAYS,
    extra: Sequence[Row] = (),
    tvdb: SpecialsTable = NO_SPECIALS,
) -> Layout:
    """Place every release by the snapshot, group the ones one tile holds."""
    rows: list[Row] = list(extra)
    by_folder = {release.folder: release for release in releases}
    shows: dict[int, Show] = {}
    placed: dict[str, Placement] = {}
    failures: dict[str, list[str]] = {}
    specials: list[Special] = []
    films: list[FilmRecord] = []

    def load(show_id: int) -> Show:
        return structure.show(show_id)

    for release in releases:
        node = snapshot.node(release.key)
        facts = release.facts
        candidate = _special_candidate(release, node)
        if candidate is not None:
            specials.append(candidate)
            continue
        film = _film(release, node)
        if film is not None:
            films.append(film)
            rows.append(
                Row(
                    release.folder,
                    release.mal_id,
                    release.ordinary,
                    "single",
                    _special(release, node),
                    evidence="snapshot",
                    source_id=release.source_id,
                    proof=release.proof,
                    anilist_id=release.anilist_id,
                )
            )
            continue
        if facts is not None and not facts.is_series:
            rows.append(
                Row(
                    release.folder,
                    release.mal_id,
                    release.ordinary,
                    "single",
                    _special(release, node),
                    evidence="snapshot",
                    source_id=release.source_id,
                    proof=release.proof,
                    anilist_id=release.anilist_id,
                )
            )
            continue
        if facts is not None and facts.airing:
            rows.append(
                Row(
                    release.folder,
                    release.mal_id,
                    release.ordinary,
                    "single",
                    "still airing: MAL states no episode count yet",
                    source_id=release.source_id,
                    proof=release.proof,
                    anilist_id=release.anilist_id,
                )
            )
            continue
        if node is None:
            rows.append(
                Row(
                    release.folder,
                    release.mal_id,
                    release.ordinary,
                    "note",
                    f"the snapshot does not list {release.named}: no offset to apply",
                    source_id=release.source_id,
                    proof=release.proof,
                    anilist_id=release.anilist_id,
                )
            )
            continue
        tries: list[str] = []
        found: Placement | None = None
        for show_id in node.shows:
            show = _read_show(show_id, shows, load, tries)
            if show is None:
                continue
            try:
                window = snapshot.window(release.key, show, release.labels)
            except EdgeError as exc:
                tries.append(str(exc))
                continue
            mismatch = _air_contradiction(
                show,
                window.base,
                release.ordinary,
                release,
                tolerance=tolerance,
                check_end=False,
            )
            if mismatch is not None:
                tries.append(f"{window.edge}: {mismatch}")
                continue
            found = Placement(show=show, window=window, evidence="snapshot")
            break
        if found is None and node.tvdb:
            group = _tvdb_subject(release, node, releases, snapshot)
            if group is not None:
                subject, candidates = group
                for show_id in candidates:
                    show = _read_show(show_id, shows, load, tries)
                    if show is None:
                        continue
                    try:
                        window = _ordinal_window(
                            node, subject, show, release, tolerance=tolerance
                        )
                    except EdgeError as exc:
                        tries.append(str(exc))
                        continue
                    found = Placement(show=show, window=window, evidence="ordinal")
                    break
        if found is None:
            if not node.shows and not node.tvdb and not node.movies:
                tries.append(f"the snapshot names no TMDB target for {release.named}")
            failures[release.folder] = tries or ["the snapshot places it nowhere"]
            continue
        placed[release.folder] = found

    if failures:
        partial: dict[int, list[Member]] = {}
        for folder, placement in placed.items():
            partial.setdefault(placement.show.id, []).append(
                Member(
                    by_folder[folder],
                    placement.window.base,
                    placement.window,
                    evidence=placement.evidence,
                )
            )
        for folder in list(failures):
            release = by_folder[folder]
            node = snapshot.node(release.key)
            if node is None or len(node.shows) != 1 or node.movies:
                continue
            show = _read_show(node.shows[0], shows, load, failures[folder])
            if show is None:
                continue
            try:
                window = _continuation_window(
                    node, show, release, partial.get(show.id, ()), tolerance=tolerance
                )
            except EdgeError as exc:
                failures[folder].append(str(exc))
                continue
            placed[folder] = Placement(show=show, window=window, evidence="continuation")
            partial.setdefault(show.id, []).append(
                Member(release, window.base, window, evidence="continuation")
            )
            del failures[folder]

    by_show: dict[int, list[Member]] = {}
    if specials:
        appended, special_rows, _ = _append_chain(
            specials,
            placed,
            shows,
            by_folder,
            snapshot,
            load,
            tolerance=tolerance,
            specials=tvdb,
        )
        placed.update(appended)
        rows.extend(special_rows)
    for folder, placement in placed.items():
        by_show.setdefault(placement.show.id, []).append(
            Member(
                by_folder[folder],
                placement.window.base,
                placement.window,
                evidence=placement.evidence,
            )
        )
    for members in by_show.values():
        members.sort(key=lambda member: (member.base, member.release.folder))

    clean, clashes = _separate(by_show)
    tiles = _tiles(clean, shows)
    needed = {member.release.folder for tile in tiles for member in tile.members}
    holders = {
        show_id: {member.release.folder for member in members}
        for show_id, members in clean.items()
    }

    for folder, (show_id, other) in clashes.items():
        release = by_folder[folder]
        rows.append(
            Row(
                release.folder,
                release.mal_id,
                release.ordinary,
                "refused",
                f"its window overlaps {other!r} on TMDB {show_id}: two folders "
                f"claim the same episodes",
                source_id=release.source_id,
                proof=release.proof,
            )
        )
    for folder, reasons in failures.items():
        release = by_folder[folder]
        blocking = sorted(
            {
                f"TMDB {show_id}"
                for show_id in _wanted_shows(release, snapshot, releases)
                for name in holders.get(show_id, set())
                if name != folder
            }
        )
        detail = "; ".join(reasons)
        if blocking:
            rows.append(
                Row(
                    release.folder,
                    release.mal_id,
                    release.ordinary,
                    "refused",
                    f"{detail}: {', '.join(blocking)} needs this folder, so it is not placed",
                    source_id=release.source_id,
                    proof=release.proof,
                )
            )
        else:
            rows.append(
                Row(
                    release.folder,
                    release.mal_id,
                    release.ordinary,
                    "note",
                    f"{detail}: no other release of that show is folded, "
                    f"so the folder keeps its own layout",
                    source_id=release.source_id,
                    proof=release.proof,
                )
            )

    for tile in tiles:
        for member in tile.members:
            release = member.release
            where = _span(tile.show, member.base, release.ordinary)
            if member is tile.root:
                detail = f"tile root of TMDB {tile.show.id} {tile.show.name!r}"
            elif member.evidence == "append":
                detail = (
                    f"appends to {tile.root.release.folder!r} at {where}, after the "
                    f"season it continues: {member.window.edge}"
                )
            else:
                detail = f"merges into {tile.root.release.folder!r} at {where}"
            if member.evidence not in {"snapshot", "append"}:
                detail += f" ({member.evidence}: {member.window.edge})"
            rows.append(
                Row(
                    release.folder,
                    release.mal_id,
                    release.ordinary,
                    "folded",
                    detail,
                    member.base,
                    where,
                    tile.show.id,
                    member.window.season,
                    member.evidence,
                    release.source_id,
                    release.proof,
                )
            )

    for release in releases:
        if (
            release.folder not in placed
            or release.folder in needed
            or release.folder in clashes
            or release.folder in failures
        ):
            continue
        placement = placed[release.folder]
        show = placement.show
        rows.append(
            Row(
                release.folder,
                release.mal_id,
                release.ordinary,
                "single",
                f"only release of TMDB {show.id} {show.name!r}: keeps its own tile",
                placement.window.base,
                _span(show, placement.window.base, release.ordinary),
                show.id,
                placement.window.season,
                placement.evidence,
                release.source_id,
                release.proof,
            )
        )

    rows.sort(key=lambda row: row.folder.casefold())
    tiles.sort(key=lambda tile: (tile.show.name.casefold(), tile.root.base))
    films.sort(key=lambda film: film.folder.casefold())
    return Layout(
        tiles=tuple(tiles),
        rows=tuple(_suspects(rows, releases)),
        snapshot=snapshot.meta(),
        films=tuple(films),
    )


def _wanted_shows(
    release: Release, snapshot: Snapshot, releases: Sequence[Release]
) -> tuple[int, ...]:
    """Every TMDB show whose tile this release was trying to join."""
    node = snapshot.node(release.mal_id)
    if node is None:
        return ()
    found: list[int] = list(node.shows)
    for subject in node.tvdb:
        for other in releases:
            if other.key == release.key:
                continue
            other_node = snapshot.node(other.key)
            if other_node is None or subject not in other_node.tvdb:
                continue
            for show_id in other_node.shows:
                if show_id not in found:
                    found.append(show_id)
    return tuple(found)


def _suspects(rows: Sequence[Row], releases: Sequence[Release]) -> list[Row]:
    """Flag a folder whose name resembles neither of its MAL entry's titles."""
    titles: dict[str, tuple[str, ...]] = {}
    for release in releases:
        if release.facts is None:
            continue
        phrases = [release.facts.title]
        if release.facts.title_english:
            phrases.append(release.facts.title_english)
        titles[release.folder] = tuple(phrase for phrase in phrases if phrase)
    out: list[Row] = []
    for row in rows:
        phrases = titles.get(row.folder, ())
        likeness = max((title_score(row.folder, phrase) for phrase in phrases), default=1.0)
        detail = row.detail
        if phrases and likeness < MIN_SCORE:
            detail = (
                f"{detail} | suspect: the folder name matches no MAL title "
                f"(best {likeness:.2f} against {phrases[0]!r})"
            )
        out.append(replace(row, detail=detail))
    return out


def _separate(
    by_show: dict[int, list[Member]],
) -> tuple[dict[int, list[Member]], dict[str, tuple[int, str]]]:
    """Drop members whose windows overlap another member's on the same show.

    Two folders that claim the same episodes cannot both be placed: the tile can
    only hold one of them, and picking one by name would be a guess.  Both are
    reported instead, and the rest of the show still folds.
    """
    clean: dict[int, list[Member]] = {}
    clashes: dict[str, tuple[int, str]] = {}
    for show_id, members in by_show.items():
        kept: list[Member] = []
        for member in members:
            other = next(
                (
                    other
                    for other in members
                    if other is not member
                    and member.base < other.base + other.release.ordinary
                    and other.base < member.base + member.release.ordinary
                ),
                None,
            )
            if other is None:
                kept.append(member)
            else:
                clashes[member.release.folder] = (show_id, other.release.folder)
        clean[show_id] = kept
    return clean, clashes


def _tiles(by_show: dict[int, list[Member]], shows: dict[int, Show]) -> list[Tile]:
    """One tile per TMDB show that holds more than one release."""
    tiles: list[Tile] = []
    for show_id in sorted(by_show):
        members = by_show[show_id]
        if len(members) < 2:
            continue
        positioned = tuple(
            replace(member, position=index + 1) for index, member in enumerate(members)
        )
        tiles.append(Tile(show=shows[show_id], members=positioned))
    return tiles


def document(layout: Layout, *, generated: date) -> dict[str, object]:
    """The derived document ``plan``/``sync`` read, in canonical key order."""
    return {
        "version": 1,
        "generated": generated.isoformat(),
        "generator": GENERATOR,
        "anibridge": layout.snapshot,
        "entries": list(layout.entries),
        "films": [{"folder": film.folder, "tmdb": film.tmdb} for film in layout.films],
    }


def render_document(layout: Layout, *, generated: date) -> bytes:
    return render(document(layout, generated=generated))


def write(path: Path, data: bytes) -> bool:
    """Write only when the bytes differ, so a no-op run never touches mtime."""
    try:
        if path.read_bytes() == data:
            return False
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return True


def report(layout: Layout, *, generated: date, source: str, library: str) -> str:
    """A markdown report: what dataset placed what, then every folder's outcome."""
    stamp = layout.snapshot
    lines = [
        "# Derived anime layout",
        "",
        f"Generated {generated.isoformat()} by `mediaforge anime-layout`.",
        f"Source folders `{source}`; anime ids from `{library}`.",
        "",
        f"AniBridge snapshot: sha256 `{stamp.get('sha256', '')}`, schema "
        f"{stamp.get('schema', '')}, generated {stamp.get('generated', '')}.",
        "",
        f"{len(layout.tiles)} tile(s) hold more than one release.",
        "",
    ]
    for tile in layout.tiles:
        seasons = ", ".join(f"S{season:02d} {count}" for season, count in tile.show.seasons)
        lines.append(f"## {tile.show.name} ({tile.show.id})")
        lines.append("")
        lines.append(f"TMDB seasons: {seasons} = {tile.show.total} episodes.")
        lines.append("")
        lines.append(f"MAL chain: {' -> '.join(str(mal) for mal in tile.chain)}.")
        lines.append("")
        lines.append("| folder | MAL | position | files | starts | ends | evidence |")
        lines.append("|---|---|---|---|---|---|---|")
        for member in tile.members:
            last = member.base + member.release.ordinary - 1
            named = member.release.mal_id or member.release.key
            lines.append(
                f"| {member.release.folder} | {named} | {member.position} "
                f"| {member.release.ordinary} | {_label(tile.show, member.base)} "
                f"| {_label(tile.show, last)} | {member.evidence} |"
            )
        lines.append("")
        for member in tile.members:
            if member.evidence == "snapshot":
                lines.append(f"- `{member.release.folder}`: {member.window.edge}")
            elif member.evidence == "append":
                lines.append(
                    f"- `{member.release.folder}`: {member.window.edge}; its title, plot, "
                    f"air date, runtime and TMDB id come from the special's own entry, "
                    f"because TMDB has no such episode number"
                )
            elif member.evidence == "continuation":
                lines.append(
                    f"- `{member.release.folder}`: {member.window.edge} - the snapshot's "
                    f"season does not exist in TMDB, and the episodes continue directly "
                    f"after the ones already placed"
                )
            else:
                lines.append(
                    f"- `{member.release.folder}`: {member.window.edge} - the entry names "
                    f"no TMDB target of its own, so the shared TVDB show's season "
                    f"ordinals place it, verified against TMDB's season sizes and MAL's "
                    f"air dates"
                )
        lines.append("")
    lines.append("## Every source folder")
    lines.append("")
    lines.append(
        "| folder | downloader id | MAL | proof | files | TMDB | season | range | status | detail |"
    )
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for row in layout.rows:
        mal = "" if row.mal_id is None else str(row.mal_id)
        tmdb = "" if row.tmdb is None else str(row.tmdb)
        season = "" if row.season is None else f"S{row.season:02d}"
        if row.mal_id is None and row.anilist_id is not None:
            mal = f"anilist {row.anilist_id}"
        lines.append(
            f"| {row.folder} | {row.source_id or ''} | {mal} | {row.proof or ''} | "
            f"{row.files} | {tmdb} | {season} | {row.where or ''} | {row.status} | "
            f"{row.detail} |"
        )
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "GENERATOR",
    "Layout",
    "Member",
    "Placement",
    "Release",
    "Row",
    "Structure",
    "Tile",
    "TOLERANCE_DAYS",
    "derive",
    "document",
    "render_document",
    "report",
    "write",
]

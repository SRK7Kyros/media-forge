"""The AniBridge mappings snapshot: a MAL entry's window in a TMDB season.

The offset between a provider's episode numbers and the metadata provider's is a
*lookup*, never arithmetic: ``mappings.json`` (schema 3.0.3) states it directly.

    {"mal:48583": {"tmdb_show:1429:s4": {"1-12": "17-28"}}}

reads "MAL 48583's episodes 1-12 are TMDB show 1429, season 4, episodes 17-28".
The card is ``tmdb_show:<id>`` - one TMDB show is one library tile - and the
season scope plus the target range is where the folder sits inside it.  A film is
``tmdb_movie:<id>``; a special sits in ``s0``.

Four shapes occur in the data and all of them are parsed here, because a wrong
read would move hundreds of episodes: an open-ended source or target
(``"1156-"``), a comma-separated target (``"1-15,17-22,24-26"``), a ratio suffix
(``"1-3": "1-12|-4"``, four target episodes per source episode) and ``null``
(no mapping at all).

The snapshot is a *pinned* file.  AniBridge rewrites its ``v3`` release tag in
place, so a download that days later has the same URL can carry different bytes:
the digest below is the only thing that says which dataset a derivation used.
The file is cached under ``state/cache/anibridge/`` (never a media tree, never
committed) and a run must work offline from it.

Nothing here talks to the network or reads TMDB; it parses the snapshot and
answers one question - which TMDB episodes does this folder's label range fill -
leaving the structure itself to :mod:`mediaforge.tmdb_structure`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from .tmdb_structure import Show

logger = logging.getLogger(__name__)

#: The pinned ``mappings.json``, decompressed from the release's ``.zst``.  The
#: v3 tag is rewritten in place, so a digest is the only provenance there is.
PIN_SHA256 = "7d3ab8d446212e5f81a55265c9a487e2be99f58f873d13c18cca60e2cb4aba8e"
PIN_SCHEMA = "3.0.3"
PIN_GENERATED = date(2026, 11, 22)
#: Warn - never refuse - when the cache is older than this.  AniBridge's own
#: builds from 2026-11-23 to 2026-12-08 all failed, so a stale but correct file
#: is the normal case, and TMDB is re-read on every run anyway.
MAX_AGE_DAYS = 30

_RANGE = re.compile(r"^(?P<lo>\d+)(?:\s*-\s*(?P<hi>\d*))?$")
_SERIES = re.compile(
    r"^(?P<namespace>tmdb_show|tvdb_show):(?P<subject>\d+):s(?P<season>\d+)$"
)
_MOVIE = re.compile(r"^tmdb_movie:(?P<movie>\d+)$")
#: The identities a folder may be keyed by - the downloader states one of these.
#: Any other key names a database this tool has no id for.
_IDENTITY = re.compile(r"^(?P<namespace>mal|anilist):(?P<value>\d+)$")


def identity(key: str | int) -> str:
    """Normalise an identity to ``<namespace>:<id>``; an int is a MAL id."""
    if isinstance(key, int):
        return f"mal:{key}"
    text = key.strip()
    return text if ":" in text else f"mal:{text}"


def name_of(key: str | int) -> str:
    """``MAL 51535`` / ``AniList 162314``: an identity as a message names it."""
    namespace, _colon, value = identity(key).partition(":")
    return f"{'AniList' if namespace == 'anilist' else 'MAL'} {value}"


class SnapshotError(ValueError):
    """The snapshot is unreadable, unpinned, or contradicts itself."""


class EdgeError(ValueError):
    """One folder's label range does not fit the snapshot's window."""


class SpecialEntry(EdgeError):
    """The MAL entry names a special (``s0``), not a window in a season list."""


def _range(text: str) -> tuple[int, int | None]:
    match = _RANGE.match(text.strip())
    if match is None:
        raise SnapshotError(f"unreadable episode range {text!r}")
    low = int(match.group("lo"))
    high = match.group("hi")
    if high is None:
        return low, None
    if high == "":
        return low, None
    value = int(high)
    if value < low:
        raise SnapshotError(f"backwards episode range {text!r}")
    return low, value


def _width(span: tuple[int, int | None]) -> int | None:
    low, high = span
    return None if high is None else high - low + 1


@dataclass(frozen=True, slots=True)
class Piece:
    """One ``source -> targets`` mapping of an edge, before TMDB resolves it.

    ``targets`` is a tuple because the format allows a comma-separated target
    (disjoint episode blocks).  ``stride`` is 1 unless the value carried a
    ``|N`` suffix: N target episodes per source episode, which is a merged file.
    """

    source: tuple[int, int | None]
    targets: tuple[tuple[int, int | None], ...]
    stride: int = 1
    unmapped: bool = False
    defect: str | None = None

    @property
    def width(self) -> int | None:
        return _width(self.source)

    @property
    def target_width(self) -> int:
        return sum(_width(block) or 0 for block in self.targets)

    def covers(self, label: int) -> bool:
        low, high = self.source
        return label >= low and (high is None or label <= high)

    def target(self, label: int) -> int:
        """The episode number a source label lands on, inside its season."""
        if not self.covers(label):
            raise EdgeError(f"{label} is outside the mapped source range")
        if self.unmapped or not self.targets:
            raise EdgeError("the snapshot marks this range unmapped")
        if self.defect:
            raise EdgeError(self.defect)
        position = (label - self.source[0]) * self.stride
        for low, high in self.targets:
            span = _width((low, high))
            if span is None or position < span:
                return low + position
            position -= span
        raise EdgeError(f"{label} runs past the mapped target range")


@dataclass(frozen=True, slots=True)
class Edge:
    """One ``<namespace>:<id>:s<k>`` key's mapping, per comma block."""

    namespace: str
    subject: int
    season: int
    piece: Piece

    @property
    def label(self) -> str:
        low, high = self.piece.source
        source = f"{low}-{'' if high is None else high}"
        if self.piece.unmapped or not self.piece.targets:
            return f"{self.namespace}:{self.subject}:s{self.season} {source} -> unmapped"
        targets = ", ".join(f"{a}-{'' if b is None else b}" for a, b in self.piece.targets)
        suffix = f"|{self.piece.stride}" if self.piece.stride != 1 else ""
        return (
            f"{self.namespace}:{self.subject}:s{self.season} {source} -> {targets}{suffix}"
        )


@dataclass(frozen=True, slots=True)
class Node:
    """Everything the snapshot says about one MAL entry.

    Only ``tmdb_show``/``tvdb_show`` edges are kept: an AniList, AniDB or IMDb
    key names no library item, so it could not place a folder even in principle.
    """

    edges: tuple[Edge, ...]
    movies: tuple[int, ...]
    explicit_null: bool

    def subjects(self, namespace: str) -> tuple[int, ...]:
        seen: list[int] = []
        for edge in self.edges:
            if edge.namespace == namespace and edge.subject not in seen:
                seen.append(edge.subject)
        return tuple(seen)

    @property
    def shows(self) -> tuple[int, ...]:
        return self.subjects("tmdb_show")

    @property
    def tvdb(self) -> tuple[int, ...]:
        return self.subjects("tvdb_show")


@dataclass(frozen=True, slots=True)
class Window:
    """A folder placed: which episodes of one show its files fill."""

    show: int
    season: int
    first: int
    last: int
    base: int
    edge: str


@dataclass(frozen=True, slots=True)
class Snapshot:
    """A parsed, digest-checked snapshot.

    ``nodes`` is keyed by the same identity the downloader states for a folder:
    ``mal:<id>`` for every MAL entry, and ``anilist:<id>`` for the AniList keys
    the snapshot also carries.  AniList matters because a downloader sometimes
    states an AniList id and no MAL one at all - the site's own payload answers
    ``mal_id: null`` for a title the two databases file differently - and that
    key still names the TMDB season and episode, which is what places the folder.
    """

    nodes: Mapping[str, Node]
    sha256: str
    schema: str
    generated: date | None
    source: str

    def meta(self) -> dict[str, object]:
        """The provenance a derived document records alongside its layout."""
        return {
            "sha256": self.sha256,
            "schema": self.schema,
            "generated": self.generated.isoformat() if self.generated else None,
            "source": self.source,
        }

    def node(self, key: str | int) -> Node | None:
        """The node one identity names: ``"anilist:162314"``, or a MAL id."""
        return self.nodes.get(identity(key))

    def movie_nodes(self) -> dict[int, tuple[str, ...]]:
        """TMDB film id -> every identity whose node names it (the reverse edge).

        The file is written forward - a MAL entry names its TMDB film - so a folder
        that states no id needs the direction the file does not have.  Built from the
        parsed nodes, so it can only name an identity the snapshot itself states.
        """
        index: dict[int, list[str]] = {}
        for key, node in self.nodes.items():
            for movie in node.movies:
                index.setdefault(movie, []).append(key)
        return {movie: tuple(sorted(keys)) for movie, keys in index.items()}

    def window(self, key: str | int, show: Show, labels: Sequence[int]) -> Window:
        """Place this folder's labels inside ``show``, or raise :class:`EdgeError`.

        The labels are the *source* episode numbers of the folder's ordinary
        files, ascending.  Each is mapped through the snapshot's edge to a TMDB
        episode number, then looked up in the show's own episode list - so the
        answer is an index into TMDB's structure, never a number computed from a
        season size.
        """
        node = self.node(key)
        named = name_of(key)
        if node is None:
            raise EdgeError(f"the snapshot does not list {named}")
        edges = [
            edge
            for edge in node.edges
            if edge.namespace == "tmdb_show" and edge.subject == show.id
        ]
        if not edges:
            raise EdgeError(f"the snapshot names no tmdb_show target for {named}")
        if all(edge.season == 0 for edge in edges):
            raise SpecialEntry(
                f"the snapshot files {named} in TMDB season 0 "
                f"({edges[0].label}): a special, not a season window"
            )
        if not labels:
            raise EdgeError("the folder holds no ordinary episode")

        ordered = tuple(sorted(labels))
        if ordered != tuple(range(ordered[0], ordered[0] + len(ordered))):
            gaps = [
                right - left
                for left, right in zip(ordered, ordered[1:], strict=False)
                if right != left + 1
            ]
            raise EdgeError(
                f"the folder's labels are not contiguous from {ordered[0]} "
                f"({len(ordered)} files, {sum(gaps)} missing)"
            )

        index = {
            (episode.season, episode.number): spot for spot, episode in enumerate(show.episodes)
        }
        placements: list[tuple[Edge, int, int, str]] = []
        failures: list[str] = []
        for edge in edges:
            if edge.season < 1 or edge.piece.unmapped:
                continue
            if edge.piece.stride != 1:
                failures.append(
                    f"{edge.label}: {edge.piece.stride} target episodes per source "
                    f"episode is a merged file this record cannot state"
                )
                continue
            if not all(edge.piece.covers(label) for label in ordered):
                failures.append(f"{edge.label}: the folder's labels are outside it")
                continue
            try:
                spots = [index[(edge.season, edge.piece.target(label))] for label in ordered]
            except KeyError as missing:
                season, number = missing.args[0]
                failures.append(
                    f"{edge.label}: TMDB {show.id} has no S{season:02d}E{number:02d}"
                )
                continue
            except EdgeError as exc:
                failures.append(f"{edge.label}: {exc}")
                continue
            if spots != list(range(spots[0], spots[0] + len(spots))):
                failures.append(f"{edge.label}: the mapped episodes are not consecutive")
                continue
            placements.append((edge, spots[0], spots[-1], edge.label))

        if not placements:
            composed = self._compose(key, show, ordered, index, edges, failures)
            if composed is not None:
                return composed
            planted = "; ".join(failures) or "no season mapping"
            raise EdgeError(f"{named} does not fit TMDB {show.id}: {planted}")
        seasons = {edge.season for edge, _base, _last, _label in placements}
        if len(seasons) > 1:
            s_named = ", ".join(f"s{season}" for season in sorted(seasons))
            raise EdgeError(
                f"the snapshot maps {named} into {s_named}: two windows, "
                f"so the snapshot contradicts TMDB {show.id}'s structure"
            )
        edge, base, last, label = placements[0]
        return Window(
            show=show.id,
            season=edge.season,
            first=ordered[0],
            last=ordered[-1],
            base=base,
            edge=label,
        )

    @staticmethod
    def _compose(
        key: str | int,
        show: Show,
        ordered: tuple[int, ...],
        index: Mapping[tuple[int, int], int],
        edges: Sequence[Edge],
        failures: list[str],
    ) -> Window | None:
        """Place a folder whose range crosses several season edges (One Piece).

        Each label must be covered by exactly one season edge - an overlap is
        two readings of the same episode, and picking one would be a guess - and
        the resolved TMDB positions must run forwards with no gap.
        """
        usable = [
            edge
            for edge in edges
            if edge.season >= 1 and not edge.piece.unmapped and edge.piece.stride == 1
        ]
        spots: list[int] = []
        seasons: list[int] = []
        labels_used: list[str] = []
        for label in ordered:
            covering = [edge for edge in usable if edge.piece.covers(label)]
            if not covering:
                failures.append(f"label {label} is outside every mapped range")
                return None
            resolved: list[tuple[Edge, int]] = []
            for edge in covering:
                try:
                    spot = index[(edge.season, edge.piece.target(label))]
                except (KeyError, EdgeError):
                    continue
                resolved.append((edge, spot))
            distinct = {spot for _edge, spot in resolved}
            if len(distinct) != 1:
                named = ", ".join(
                    sorted(
                        {
                            f"S{edge.season:02d}E{edge.piece.target(label):02d}"
                            for edge, _spot in resolved
                        }
                    )
                )
                failures.append(
                    f"label {label} resolves to {len(distinct)} TMDB episodes "
                    f"({named or 'none'})"
                )
                return None
            edge, spot = resolved[0]
            spots.append(spot)
            seasons.append(edge.season)
            labels_used.append(edge.label)
        if spots != list(range(spots[0], spots[0] + len(spots))):
            failures.append("the composed window is not consecutive in TMDB")
            return None
        if any(right < left for left, right in zip(seasons, seasons[1:], strict=False)):
            failures.append("the composed window does not run forward through seasons")
            return None
        return Window(
            show=show.id,
            season=seasons[0],
            first=ordered[0],
            last=ordered[-1],
            base=spots[0],
            edge=f"s{seasons[0]}..s{seasons[-1]} {ordered[0]}-{ordered[-1]} -> composed",
        )


def _piece(source_text: str, value: object) -> Piece:
    """Parse one ``source: target`` pair.

    A comma-separated target is one source range mapped onto disjoint target
    blocks; a ``|N`` suffix is the ratio between the two widths, so the widths
    must agree or the pair is not a mapping at all.
    """
    source = _range(source_text)
    if value is None:
        return Piece(source=source, targets=(), unmapped=True)
    if not isinstance(value, str):
        raise SnapshotError(f"{source_text}: expected a range string or null")
    stride = 1
    blocks: list[tuple[int, int | None]] = []
    for part in value.split(","):
        if not part.strip():
            continue
        head, bar, tail = part.partition("|")
        if bar:
            try:
                stride = int(tail.strip())
            except ValueError as exc:
                raise SnapshotError(f"{source_text}: unreadable ratio {tail!r}") from exc
            if stride == 0:
                raise SnapshotError(f"{source_text}: ratio {tail!r} is zero")
        blocks.append(_range(head))
    if not blocks:
        raise SnapshotError(f"{source_text}: empty target")
    piece = Piece(source=source, targets=tuple(blocks), stride=stride)
    source_width = piece.width
    target_width = sum(_width(block) or 0 for block in piece.targets)
    if source_width is None or any(_width(block) is None for block in piece.targets):
        return piece
    # A positive ratio groups that many source episodes onto one target episode;
    # a negative one spreads one source episode over that many targets.  Either
    # way the two widths must agree exactly, or the pair is not a mapping.
    if piece.stride > 0:
        expected, remainder = divmod(source_width, piece.stride)
        if remainder:
            raise SnapshotError(
                f"{source_text}: {source_width} source episodes do not group "
                f"{piece.stride} to a target episode"
            )
    else:
        expected = source_width * -piece.stride
    if expected != target_width:
        return replace(
            piece,
            defect=(
                f"{source_width} source episodes at ratio {piece.stride} do not "
                f"fill {target_width} target episodes"
            ),
        )
    return piece


def _node(value: object, where: str) -> Node:
    if value is None:
        return Node((), (), True)
    if not isinstance(value, dict):
        raise SnapshotError(f"{where}: expected an object or null")
    edges: list[Edge] = []
    movies: list[int] = []
    for key, mapping in value.items():
        if not isinstance(key, str):
            continue
        series = _SERIES.match(key)
        if series is not None:
            if mapping is None:
                continue
            if not isinstance(mapping, dict):
                raise SnapshotError(f"{where}: {key} must map ranges to ranges")
            for source_text, target in mapping.items():
                edges.append(
                    Edge(
                        namespace=series.group("namespace"),
                        subject=int(series.group("subject")),
                        season=int(series.group("season")),
                        piece=_piece(source_text, target),
                    )
                )
            continue
        movie = _MOVIE.match(key)
        if movie is not None:
            movies.append(int(movie.group("movie")))
    return Node(tuple(edges), tuple(movies), False)


def parse(document: object, *, sha256: str = "", source: str = "<snapshot>") -> Snapshot:
    """Validate a snapshot document. ``$meta`` is checked, unknown keys ignored."""
    if not isinstance(document, dict):
        raise SnapshotError(f"{source}: expected an object at the top level")
    meta = document.get("$meta")
    schema = ""
    generated: date | None = None
    if isinstance(meta, dict):
        schema = str(meta.get("schema_version") or "")
        stamp = meta.get("generated_on")
        if isinstance(stamp, str):
            try:
                generated = date.fromisoformat(stamp[:10])
            except ValueError:
                generated = None
    if schema != PIN_SCHEMA:
        raise SnapshotError(
            f"{source}: schema {schema or 'absent'}, this reader understands {PIN_SCHEMA}"
        )
    nodes: dict[str, Node] = {}
    for key, value in document.items():
        if not isinstance(key, str):
            continue
        found = _IDENTITY.match(key)
        if found is None:
            continue
        nodes[key] = _node(value, f"{source}: {key}")
    return Snapshot(nodes=nodes, sha256=sha256, schema=schema, generated=generated, source=source)


def load(path: Path, *, pinned: bool = True, today: date | None = None) -> Snapshot:
    """Read and digest-check the cached snapshot; warn when it is getting old."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SnapshotError(
            f"{path}: {exc} - fetch AniBridge's v3 mappings.json into "
            f"state/cache/anibridge/ (docs/derived-layouts.md)"
        ) from exc
    digest = hashlib.sha256(raw).hexdigest()
    if pinned and digest != PIN_SHA256:
        raise SnapshotError(
            f"{path}: sha256 {digest} is not the pinned {PIN_SHA256}; pass "
            f"--allow-unpinned to use a newer snapshot, and update PIN_SHA256"
        )
    try:
        document = json.loads(raw)
    except ValueError as exc:
        raise SnapshotError(f"{path}: not valid JSON ({exc})") from exc
    snapshot = parse(document, sha256=digest, source=path.name)
    stamp = today or date.today()
    if snapshot.generated is not None:
        age = (stamp - snapshot.generated).days
        if age > MAX_AGE_DAYS:
            logger.warning(
                "anibridge snapshot %s was generated %s (%d days old); TMDB is "
                "re-read either way, so only the MAL/TMDB boundary is dated",
                path.name,
                snapshot.generated.isoformat(),
                age,
            )
    return snapshot


def summary(snapshot: Snapshot) -> str:
    """One line for the report: what dataset the derivation was taken from."""
    generated = snapshot.generated.isoformat() if snapshot.generated else "unknown"
    mal = sum(1 for key in snapshot.nodes if key.startswith("mal:"))
    return (
        f"AniBridge snapshot {snapshot.sha256[:12]} schema {snapshot.schema} "
        f"generated {generated}, {mal} MAL entries"
    )


__all__ = [
    "Edge",
    "EdgeError",
    "MAX_AGE_DAYS",
    "Node",
    "PIN_GENERATED",
    "PIN_SCHEMA",
    "PIN_SHA256",
    "Piece",
    "Snapshot",
    "SnapshotError",
    "SpecialEntry",
    "Window",
    "identity",
    "load",
    "name_of",
    "parse",
    "summary",
]

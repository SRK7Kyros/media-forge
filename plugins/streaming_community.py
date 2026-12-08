"""Plugin: the streaming-community downloader's library tree.

Recognised by three independent signals that all hold on the real tree: a JSON
sidecar beside every title, ``(<year>)`` at the end of most folder names, and
either one ``<Folder> <res>.mkv`` movie file or ``<Folder> <res> - SxxEyy.mkv``
episodes. The order prefix (``MCU 4.2 - ``) is read, then dropped from the name
and carried in the NFO instead.

A third shape sits in the same tree: the downloader's anime runs
(``<Folder> <res> - E001.mkv``), absolute-numbered and with no season, which go
to the anime library through the same season snapshot the animeunity plugin
uses. Without that, every folder became one movie and every episode after the
first was dropped as a collision.

A fourth shape is that run's multi-season form: the provider publishes every
season as its own entry (``My Hero Academia 2``, ``My Hero Academia 3``), so the
tree holds one folder per season, each numbering its episodes from 1 again.
:mod:`mediaforge.naming.split_seasons` folds those folders back onto the sibling
that is season 1, because the metadata provider has one show with N seasons.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from mediaforge import naming
from mediaforge.models import NfoSpec, PlannedItem
from mediaforge.naming import derived, franchise, parse, split_seasons
from mediaforge.naming import seasons as seasonmap
from mediaforge.plugin_api import DetectContext, Detected, PlanContext, read_bool

logger = logging.getLogger(__name__)

id = "streaming_community"
name = "streaming-community downloader"
version = "2"
priority = 10
default_library = "shows"

#: The season snapshot ships beside the plugin; ``MF_SEASON_MAP`` overrides it.
SEASON_MAP = Path(__file__).with_name("anime_seasons.json")
#: The derived layouts ship beside the plugin too; ``MF_ANIME_DERIVED`` overrides.
DERIVED_MAP = Path(__file__).with_name("anime_derived.json")

YEAR_TAIL = re.compile(r"\(\d{4}\)\s*$")
EPISODE_NAME = re.compile(r"S\d{1,2}\s*E\d{1,4}", re.IGNORECASE)
ORDER_PREFIX = re.compile(r"^MCU \d+(?:\.\d+)+ - ")
# The episode label may carry the resolution after it: the downloader moved the
# token from ``... 1080p - E01.mkv`` to ``... - E01 1080p.mkv`` on 2026-12-05, and
# both shapes name the same episode. Anchoring on ``- E01`` alone read every
# renamed folder as a single movie and collapsed its episodes onto one target -
# the same shape of failure as the 2026-11-28 pass noted in the tests.
#
# The label may also name a run: the downloader merges a provider arc into one
# video and says so in the name (``- E0185-E0188 480p.mkv``). That file is ONE
# episode covering four labels, never a movie: without the range branch it fell
# through to ``movie_layout`` and 26 of the 27 real files got no link at all,
# while the 27th put a fake movie in the Movies library.
ABSOLUTE_EPISODE = re.compile(
    r"\s+-\s+E(?P<start>\d{1,4})(?:-E?(?P<end>\d{1,4}))?(?:\s+\d{3,4}[pi])?$",
    re.IGNORECASE,
)
# A between-episodes special, which the downloader labels ``SP01`` (its
# ``plugins/animeunity.py`` files an entry the site numbers ``13.5`` that way).
# It is NOT an episode and must not be matched by ABSOLUTE_EPISODE: the two
# shows that carry one (Solo Leveling, Fairy Tail: 100 Years Quest) file it on
# TMDb as their season-0 episode 1, so it belongs in ``Season 00`` - where the
# Jellyfin Season 0 folder is the only placement measured to keep it at all
# (a ``S01E13.5`` name is dropped by the scanner outright, and ``13.5`` in an
# .nfo is truncated to 13, colliding with the real episode 13).
SPECIAL_EPISODE = re.compile(
    r"\s+-\s+SP(?P<index>\d{1,2})(?:\s+\d{3,4}[pi])?$",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class EpisodeSpan:
    """The labels one file holds: ``E0185-E0188`` is ``start=185, end=188``."""

    start: int
    end: int | None = None

    @property
    def last(self) -> int:
        return self.start if self.end is None else self.end


def _season_map_path(options: Mapping[str, str]) -> Path:
    configured = options.get("MF_SEASON_MAP", "").strip()
    return Path(configured).expanduser() if configured else SEASON_MAP


def _derived_records(options: Mapping[str, str]) -> dict[str, derived.DerivedRecord]:
    """The derived layouts this run may use; ``MF_ANIME_DERIVED`` names the file.

    The shipped document is the default, like the season snapshot. A folder
    absent from it keeps the name-ordinal layout - which is why a partial run
    (One Piece holds E0385-E1180) is left exactly as it is.
    """
    configured = options.get("MF_ANIME_DERIVED", "").strip()
    return derived.load(Path(configured).expanduser() if configured else DERIVED_MAP)


def _anchor_title(name: str, split: dict[str, split_seasons.SeasonRef]):
    """The title whose tile a sibling folder is planned into.

    ``Haikyu!! 4 (2020)`` is season 4 of ``Haikyu!! (2014)``, so the anchor's
    title is the one every episode of the family lands under; a folder no split
    claims is its own anchor.
    """
    ref = split.get(name)
    return parse.split_year(ref.anchor if ref is not None else name)


def _sibling_anchor(name: str, by_dir: dict[str, list]) -> str:
    """The folder ``name`` must be present in this root, case-insensitively."""
    wanted = " ".join(name.split()).casefold()
    for folder in by_dir:
        if " ".join(folder.split()).casefold() == wanted:
            return folder
    raise ValueError(
        f"a derived record merges into {name!r}, which no title folder in this "
        "source root carries; refusing rather than planning a tile that does not exist"
    )


def _episode_span(name: str) -> EpisodeSpan | None:
    """``"Bleach (2004) 1080p - E001.mkv"`` → ``1``; a movie name → ``None``.

    The renamed shape ``"Bleach (2004) - E001 1080p.mkv"`` answers ``1`` too, and
    ``"... - E0185-E0188 480p.mkv"`` answers ``185-188``. A backwards run keeps
    the label the name states first: ``E0185-E0180`` is one episode, not a range.
    """
    match = ABSOLUTE_EPISODE.search(Path(name).stem)
    if match is None:
        return None
    start = int(match.group("start"))
    end = int(match.group("end")) if match.group("end") else None
    return EpisodeSpan(start, end if end is not None and end > start else None)


def _special_index(name: str) -> int | None:
    """``"... - SP01 1080p.mkv"`` → ``1``; a numbered episode or a movie → ``None``."""
    match = SPECIAL_EPISODE.search(Path(name).stem)
    if match is None:
        return None
    index = int(match.group("index"))
    return index if index >= 1 else None


def detect(ctx: DetectContext) -> Detected:
    dirs = [d for d in ctx.dirs if d.video_count or d.sidecar_names]
    if not dirs:
        return Detected(id, 0.0, ("no populated folders",))

    score = 0.0
    reasons: list[str] = []
    total = max(1, ctx.total_files)

    if ctx.extension_histogram.get(".mkv", 0) / total >= 0.95:
        score += 0.15
        reasons.append("95%+ of videos are .mkv")

    dated = sum(1 for d in dirs if YEAR_TAIL.search(d.name))
    if dated >= 0.6 * len(dirs):
        score += 0.20
        reasons.append("most folders end with (YYYY)")

    with_json = sum(
        1 for d in dirs if any(n.lower().endswith(".json") for n in d.sidecar_names)
    )
    if with_json >= 0.5 * len(dirs):
        score += 0.50
        reasons.append("JSON sidecar beside the videos")

    if any(EPISODE_NAME.search(n) for d in dirs for n in d.sample_names):
        score += 0.15
        reasons.append("SxxEyy episode names")

    if any(ORDER_PREFIX.match(d.name) for d in dirs):
        score += 0.10
        reasons.append("numbered order prefixes")

    return Detected(id, min(1.0, score), tuple(reasons))


def _item(source, layout: naming.Layout) -> PlannedItem:
    return PlannedItem(
        source=source,
        target=layout.target,
        nfos=layout.nfos,
        sort_title=layout.sort_title,
        franchise=layout.franchise,
        order=layout.order,
        plugin_id=id,
    )


def plan(ctx: PlanContext):
    sorttitle = read_bool(ctx.options, "MF_NFO_SORTTITLE", True)
    set_enabled = read_bool(ctx.options, "MF_NFO_SET", True)
    emit_nfo = read_bool(ctx.options, "MF_NFO_ENABLED", True)
    map_entries = (
        ()
        if read_bool(ctx.options, "MF_ANIME_SINGLE_SEASON", False)
        else seasonmap.load(_season_map_path(ctx.options))
    )

    by_dir: dict[str, list] = defaultdict(list)
    for media in ctx.files:
        parts = media.relpath.parts
        if len(parts) < 2:
            continue  # a loose file in the root has no title to take
        by_dir[parts[0]].append(media)

    split_into_seasons = split_seasons.resolve(
        (name, len(files)) for name, files in by_dir.items()
    )
    derived_records = _derived_records(ctx.options)

    for dir_name in sorted(by_dir):
        files = sorted(by_dir[dir_name], key=lambda m: m.path.name)
        season_ref = split_into_seasons.get(dir_name)
        record = derived.find(derived_records, dir_name)
        title_year = parse.split_year(dir_name)
        match = franchise.resolve(title_year.base)
        clean = match.clean_title if match else title_year.base
        folder = naming.clone_folder(clean, title_year.year)

        episodes = [(m, parse.parse_season_episode(m.path.name)) for m in files]
        shows = [(m, ref) for m, ref in episodes if ref is not None]
        numbered: list[tuple] = []
        specials: list[tuple] = []
        movies = []
        for media, ref in episodes:
            if ref is not None:
                continue
            special = _special_index(media.path.name)
            if special is not None:
                specials.append((media, special))
                continue
            span = _episode_span(media.path.name)
            if span is None:
                movies.append(media)
            else:
                numbered.append((media, span))

        if shows:
            show_nfo = (
                naming.tvshow_spec(match, display_order=None, sorttitle=sorttitle)
                if emit_nfo
                else None
            )
            for media, ref in shows:
                assert ref is not None
                layout = naming.episode_layout(
                    "shows",
                    folder,
                    ref.season,
                    ref.episode,
                    media.path.suffix.lower(),
                    match,
                    show_nfo=show_nfo,
                    sorttitle=sorttitle,
                )
                yield _item(media, layout)

        if numbered or specials:
            if record is not None and record.merge_into is not None:
                anime_title = _anchor_title(
                    _sibling_anchor(record.merge_into, by_dir), split_into_seasons
                )
            else:
                anime_title = (
                    parse.split_year(season_ref.anchor) if season_ref is not None else title_year
                )
            yield from _anime_items(
                numbered,
                anime_title,
                map_entries,
                emit_nfo=emit_nfo,
                sorttitle=sorttitle,
                season=None if season_ref is None else season_ref.season,
                specials=specials,
                record=record,
            )

        for media in movies:
            layout = naming.movie_layout(
                "movies",
                folder,
                media.path.suffix.lower(),
                match,
                emit_nfo=emit_nfo,
                sorttitle=sorttitle,
                set_enabled=set_enabled,
            )
            yield _item(media, layout)


def _season_last_episode(show: seasonmap.ShowSeasons, season: int) -> int | None:
    bounds = show.season_range(season)
    if bounds is None:
        return None
    _first, last_absolute, count = bounds
    return last_absolute if show.mode == "absolute" else count


def _layout_numbers(
    show: seasonmap.ShowSeasons | None,
    span: EpisodeSpan,
    season: int | None,
) -> tuple[int, int, int | None]:
    """Season, first label and last label of one file, in the anime layout.

    An unmapped show, or a folder the provider split off, keeps absolute labels
    in one season, so a run survives unchanged. A mapped show places the run by
    its first label, and the last label is that season's own number for the end.
    ``IndexNumberEnd`` cannot cross a season and a file is one item, so a run that
    straddles a boundary stops at its season's last episode - measured on One
    Piece's 692/693 edge.
    """
    if show is None:
        return (season or 1), span.start, span.end
    start = show.resolve(span.start)
    if start is None:
        # Past the snapshot: place() logs the fallback and keeps Season 01.
        season_no, episode = seasonmap.place(show, span.start)
        return season_no, episode, span.end
    season_no, episode = start
    if span.end is None:
        return season_no, episode, None
    end = show.resolve(span.end)
    if end is not None and end[0] == season_no:
        return season_no, episode, end[1]
    last = _season_last_episode(show, season_no)
    if last is None:
        return season_no, episode, span.end
    logger.warning(
        "%s: %d-%d starts in Season %02d and ends outside it; the item keeps %d-%d",
        show.title,
        span.start,
        span.end,
        season_no,
        episode,
        last,
    )
    return season_no, episode, last


def _anime_items(
    numbered,
    title_year,
    map_entries,
    *,
    emit_nfo: bool,
    sorttitle: bool,
    season: int | None = None,
    specials: list[tuple] = (),
    record: derived.DerivedRecord | None = None,
):
    """Absolute episodes of one folder, laid out in the anime library.

    ``season`` names the season of a folder the provider split off a multi-season
    show; its episodes restart at 1, so no snapshot can place them, and the
    season comes from the folder name instead. A show the snapshot knows keeps the
    snapshot's answer, because there the numbering is global and the map is the
    only thing that can split it.

    ``specials`` are the downloader's ``SPnn`` files. They are not episodes and
    no season map has anything to say about them: each one is Jellyfin's
    ``Season 00`` episode ``nn``, which is where a between-episodes extra belongs
    and the only placement measured to keep it (2026-12-07).

    ``record`` is this folder's derived layout
    (:mod:`mediaforge.naming.derived`): it states where the folder's window
    *starts* in the show's flattened episode list, so the season and the numbers
    come from the title's air dates instead of an ordinal in the folder name.
    The folder name still decides the destination - two provider entries of one
    show land in one folder - and a file labelled ``E00`` is not part of the
    window, so it keeps its own label in the window's first season.

    A record carrying ``merge_into`` is planned into another folder's tile, so it
    states no ``tvshow.nfo`` and no ``season.nfo`` of its own: the folder that
    owns the tile writes them, and a second, disagreeing copy of the same file
    would be a race decided by plan order.
    """
    show_title = parse.clean_show_title(title_year.base)
    folder = naming.clone_folder(show_title, title_year.year)
    merged = record is not None and record.merge_into is not None
    show = (
        None
        if record is not None
        else seasonmap.find(map_entries, show_title, title_year.year)
    )
    split = record is None and show is None and season is not None
    placed: list[tuple[tuple[int, int], int | None, EpisodeSpan, object]] = []
    if record is not None:
        show_nfo = (
            naming.tvshow_spec(
                None,
                # ``aired`` is stated because Jellyfin keeps a stored order when
                # the element is absent, and the derived layout's real
                # season/episode numbers replace the flat Season 01 ``absolute``
                # described.
                display_order="aired",
                sorttitle=sorttitle,
                empty=True,
                tmdb=record.pinned_tmdb,
            )
            if emit_nfo and not merged
            else None
        )
        ordinary = sorted(
            ((media, span) for media, span in numbered if span.start >= 1),
            key=lambda pair: pair[1].start,
        )
        for index, (media, span) in enumerate(ordinary):
            spot = record.place(index)
            if spot is None:
                continue
            season_no, episode = spot
            end: int | None = None
            if span.end is not None:
                tail = record.place(index + (span.end - span.start))
                if tail is not None and tail[0] == season_no:
                    end = tail[1]
            placed.append(((season_no, episode), end, span, media))
        for media, span in numbered:
            if span.start != 0:
                continue
            season_no, episode, end = _layout_numbers(None, span, season)
            placed.append(((season_no, episode), end, span, media))
    else:
        show_nfo = (
            naming.tvshow_spec(
                None,
                display_order=None if show is not None or split else "absolute",
                sorttitle=sorttitle,
                empty=show is not None or split,
            )
            if emit_nfo
            else None
        )
        for media, span in numbered:
            season_no, episode, end = _layout_numbers(show, span, season)
            placed.append(((season_no, episode), end, span, media))
    specs: dict[int, NfoSpec] = {}
    if emit_nfo and record is not None and not merged:
        for season_no in sorted({number for (number, _episode), _, _, _ in placed}):
            bounds = record.season_range(season_no)
            if bounds is not None:
                first, last, count = bounds
                overview = seasonmap.overview_text(season_no, None, first, last, count)
            else:
                overview = seasonmap.observed_overview(
                    season_no,
                    [
                        episode
                        for (number, episode), _, _, _ in placed
                        if number == season_no
                    ],
                )
            if overview is not None:
                specs[season_no] = naming.season_spec(season_no, overview)
    elif emit_nfo and show is not None:
        for season_no in sorted({season for (season, _), _, _, _ in placed}):
            overview = seasonmap.season_overview(show, season_no)
            if overview is not None:
                specs[season_no] = naming.season_spec(season_no, overview)
    elif show is None and emit_nfo:
        fallback = season if split and season is not None else 1
        overview = seasonmap.observed_overview(fallback, [span.start for _, span in numbered])
        specs = (
            {fallback: naming.season_spec(fallback, overview)}
            if overview is not None
            else {}
        )
    else:
        specs = {}
    for (season_no, episode), end, _span, media in placed:
        layout = naming.episode_layout(
            "anime",
            folder,
            season_no,
            episode,
            media.path.suffix.lower(),
            None,
            episode_end=end,
            show_nfo=show_nfo,
            season_nfo=specs.get(season_no),
            emit_episode_nfo=emit_nfo,
            sorttitle=sorttitle,
        )
        yield _item(media, layout)
    for media, index in specials:
        layout = naming.episode_layout(
            "anime",
            folder,
            0,
            index,
            media.path.suffix.lower(),
            None,
            show_nfo=show_nfo,
            emit_episode_nfo=emit_nfo,
            sorttitle=sorttitle,
        )
        yield _item(media, layout)

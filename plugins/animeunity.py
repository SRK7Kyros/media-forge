"""Plugin: the animeunity tree (Italian dub).

Two shapes, both present on disk: a folder of ``<Folder> - <n>.mp4`` episodes
with absolute numbering (One Piece starts at 700) and a single-file folder whose
name carries ``Movie`` (Haikyu). Episode integers are never assumed contiguous:
``Inazuma Eleven (ITA) (2008)`` has 126 files and a hole before 127.

A show listed in ``anime_seasons.json`` is laid out in its provider's seasons
instead of one flat ``Season 01``; see :mod:`mediaforge.naming.seasons`. A show
the provider splits into numbered entries (``My Hero Academia``, ``My Hero
Academia 2``) keeps one folder here too: the numbered sibling is season *n* of
the entry it names; see :mod:`mediaforge.naming.split_seasons`.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path

from mediaforge import naming
from mediaforge.models import NfoSpec, PlannedItem
from mediaforge.naming import derived, parse, split_seasons
from mediaforge.naming import seasons as seasonmap
from mediaforge.plugin_api import DetectContext, Detected, PlanContext, read_bool

id = "animeunity"
name = "animeunity (Italian dub)"
version = "2"
priority = 10
default_library = "anime"

#: The map ships beside the plugin; ``MF_SEASON_MAP`` points at another file.
SEASON_MAP = Path(__file__).with_name("anime_seasons.json")
#: The derived layouts ship beside it; ``MF_ANIME_DERIVED`` points elsewhere.
DERIVED_MAP = Path(__file__).with_name("anime_derived.json")


def _season_map_path(options: Mapping[str, str]) -> Path:
    configured = options.get("MF_SEASON_MAP", "").strip()
    return Path(configured).expanduser() if configured else SEASON_MAP


def _derived_records(options: Mapping[str, str]) -> dict[str, derived.DerivedRecord]:
    """The derived layouts this run may use; ``MF_ANIME_DERIVED`` names the file.

    The shipped document is the default, like the season snapshot. A folder
    absent from it keeps the name-ordinal layout, so a partial run stays as it
    is.
    """
    configured = options.get("MF_ANIME_DERIVED", "").strip()
    return derived.load(Path(configured).expanduser() if configured else DERIVED_MAP)

YEAR_TAIL = re.compile(r"\(\d{4}\)\s*$")
NUMBERED = re.compile(r"^(?P<base>.+?)\s+-\s+(?P<num>\d{1,4})$")
ABSOLUTE_HINT = re.compile(r"\s-\s(\d{3,4})$")


def _numbered(name: str, folder: str) -> re.Match[str] | None:
    stem = re.sub(r"\.(?:mp4|mkv|avi|m4v|ts|webm)$", "", name, flags=re.IGNORECASE)
    if not stem.lower().startswith(folder.lower()):
        return None
    return NUMBERED.match(stem)


def detect(ctx: DetectContext) -> Detected:
    dirs = [d for d in ctx.dirs if d.video_count]
    if not dirs:
        return Detected(id, 0.0, ("no video folders",))

    score = 0.0
    reasons: list[str] = []
    total = max(1, ctx.total_files)

    if ctx.extension_histogram.get(".mp4", 0) / total >= 0.90:
        score += 0.45
        reasons.append("90%+ of videos are .mp4")

    matching = sum(
        1
        for d in dirs
        if d.sample_names
        and all(_numbered(n, d.name) is not None for n in d.sample_names)
    )
    if matching >= 5 and matching >= 0.8 * len(dirs):
        score += 0.25
        reasons.append("every sampled name is '<Folder> - <n>.mp4'")

    if any(ABSOLUTE_HINT.search(n) for d in dirs for n in d.sample_names):
        score += 0.15
        reasons.append("three-digit episode numbers")

    if any(
        d.video_count == 1
        and any(n.lower().endswith("- 1.mp4") for n in d.sample_names)
        for d in dirs
    ):
        score += 0.15
        reasons.append("single-file folder numbered 1")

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


def _place(
    show: seasonmap.ShowSeasons | None, number: int, season: int | None = None
) -> tuple[int, int]:
    """Season and episode for one absolute number; flat ``Season 01`` when unmapped.

    ``season`` is the season a numbered sibling folder stands for; its episodes
    restart at 1, so the snapshot cannot place them.
    """
    if show is None and season is not None:
        return season, number
    return seasonmap.place(show, number)


def _season_nfos(
    show: seasonmap.ShowSeasons | None,
    placed: list[tuple[tuple[int, int], int]],
    *,
    fallback_season: int,
) -> dict[int, NfoSpec]:
    """One ``season.nfo`` spec per season present in this folder's episodes.

    A mapped show states its snapshot range (the counts, never TMDB's prose);
    a flat or provider-split season states the smallest to largest number on
    disk. Every episode of the same season shares the identical spec, so the
    planner writes the file once.
    """
    specs: dict[int, NfoSpec] = {}
    if show is not None:
        for season in sorted({season for (season, _), _ in placed}):
            overview = seasonmap.season_overview(show, season)
            if overview is not None:
                specs[season] = naming.season_spec(season, overview)
    else:
        numbers = [number for _, number in placed]
        overview = seasonmap.observed_overview(fallback_season, numbers)
        if overview is not None:
            specs[fallback_season] = naming.season_spec(fallback_season, overview)
    return specs


def _derived_season_nfos(
    record: derived.DerivedRecord,
    placed: list[tuple[tuple[int, int], int | None, object]],
    tile: tuple[tuple[int, int], ...] = (),
) -> dict[int, NfoSpec]:
    """One ``season.nfo`` per season this folder's derived window touches.

    The range comes from the record's own positions, never from TMDB's prose,
    for the same reason the snapshot's does: prose contradicts the counts.  A
    folder planned into a shared tile states that tile's whole range (``tile``
    carries every window in it), because the same season folder is described by
    whichever sibling holds an episode of it, and two answers would race.
    """
    specs: dict[int, NfoSpec] = {}
    for season in sorted({season for (season, _episode), _end, _media in placed}):
        bounds = record.season_range(season, tile)
        if bounds is None:
            continue
        first, last, count = bounds
        specs[season] = naming.season_spec(
            season, seasonmap.overview_text(season, None, first, last, count)
        )
    return specs


def plan(ctx: PlanContext):
    sorttitle = read_bool(ctx.options, "MF_NFO_SORTTITLE", True)
    emit_nfo = read_bool(ctx.options, "MF_NFO_ENABLED", True)
    map_entries = (
        ()
        if read_bool(ctx.options, "MF_ANIME_SINGLE_SEASON", False)
        else seasonmap.load(_season_map_path(ctx.options))
    )
    hints = re.compile(
        ctx.options.get("MF_ANIME_MOVIE_HINTS", r"\b(Movie|Film)\b"), re.IGNORECASE
    )

    by_dir: dict[str, list] = defaultdict(list)
    for media in ctx.files:
        parts = media.relpath.parts
        if len(parts) < 2:
            continue
        by_dir[parts[0]].append(media)

    split_into_seasons = split_seasons.resolve(
        (name, len(files)) for name, files in by_dir.items()
    )
    derived_records = _derived_records(ctx.options)

    for dir_name in sorted(by_dir):
        files = sorted(by_dir[dir_name], key=lambda m: m.path.name)
        season_ref = split_into_seasons.get(dir_name)
        record = derived.find(derived_records, dir_name)
        title_year = parse.split_year(season_ref.anchor if season_ref else dir_name)
        show_title = parse.clean_show_title(title_year.base)

        if record is None and len(files) == 1 and hints.search(show_title):
            folder = naming.clone_folder(parse.clean_movie_title(show_title), title_year.year)
            layout = naming.movie_layout(
                "movies",
                folder,
                files[0].path.suffix.lower(),
                None,
                emit_nfo=emit_nfo,
                sorttitle=sorttitle,
                set_enabled=read_bool(ctx.options, "MF_NFO_SET", True),
            )
            yield _item(files[0], layout)
            continue

        folder = naming.clone_folder(show_title, title_year.year)
        show = None if record is not None else seasonmap.find(
            map_entries, show_title, title_year.year
        )
        split = record is None and show is None and season_ref is not None
        show_nfo = None
        if emit_nfo:
            show_nfo = naming.tvshow_spec(
                None,
                display_order=(
                    "aired"
                    if record is not None
                    else None
                    if show is not None or split
                    else "absolute"
                ),
                sorttitle=sorttitle,
                empty=show is not None or split,
                tmdb=None if record is None else record.tvshow_tmdb,
            )
        placed: list[tuple[tuple[int, int], int | None, object]] = []
        numbered: list[tuple[tuple[int, int], int]] = []
        labelled: list[tuple[int, object]] = []
        for media in files:
            number = parse.parse_absolute_episode(media.path.name, title_year.base)
            if number is None:
                continue
            labelled.append((number, media))
        if record is not None:
            ordered = sorted(labelled)
            ordinary = [(number, media) for number, media in ordered if number >= 1]
            for index, (_number, media) in enumerate(ordinary):
                spot = record.place(index)
                if spot is not None:
                    placed.append((spot, None, media))
            for number, media in ordered:
                if number >= 1:
                    continue
                spot = _place(
                    None, number, None if season_ref is None else season_ref.season
                )
                placed.append((spot, None, media))
        else:
            for number, media in labelled:
                spot = _place(
                    show, number, None if season_ref is None else season_ref.season
                )
                placed.append((spot, None, media))
                numbered.append((spot, number))
        if not placed:
            continue
        fallback = season_ref.season if season_ref is not None and show is None else 1
        tile_owner = (
            record.merge_into
            if record is not None and record.merge_into is not None
            else dir_name
        )
        tile = derived.tile_windows(derived_records, tile_owner)
        season_specs: dict[int, NfoSpec] = {}
        if emit_nfo:
            if record is not None:
                season_specs = _derived_season_nfos(record, placed, tile)
            else:
                season_specs = _season_nfos(show, numbered, fallback_season=fallback)
        for (season, episode), end, media in placed:
            layout = naming.episode_layout(
                "anime",
                folder,
                season,
                episode,
                media.path.suffix.lower(),
                None,
                episode_end=end,
                episode_meta=(
                    record.appended_for(season, episode) if record is not None else None
                ),
                show_nfo=show_nfo,
                season_nfo=season_specs.get(season),
                emit_episode_nfo=emit_nfo,
                sorttitle=sorttitle,
            )
            yield _item(media, layout)

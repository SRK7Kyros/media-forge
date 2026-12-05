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

import re
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path

from mediaforge import naming
from mediaforge.models import NfoSpec, PlannedItem
from mediaforge.naming import franchise, parse, split_seasons
from mediaforge.naming import seasons as seasonmap
from mediaforge.plugin_api import DetectContext, Detected, PlanContext, read_bool

id = "streaming_community"
name = "streaming-community downloader"
version = "2"
priority = 10
default_library = "shows"

#: The season snapshot ships beside the plugin; ``MF_SEASON_MAP`` overrides it.
SEASON_MAP = Path(__file__).with_name("anime_seasons.json")

YEAR_TAIL = re.compile(r"\(\d{4}\)\s*$")
EPISODE_NAME = re.compile(r"S\d{1,2}\s*E\d{1,4}", re.IGNORECASE)
ORDER_PREFIX = re.compile(r"^MCU \d+(?:\.\d+)+ - ")
# The episode label may carry the resolution after it: the downloader moved the
# token from ``... 1080p - E01.mkv`` to ``... - E01 1080p.mkv`` on 2026-12-05, and
# both shapes name the same episode. Anchoring on ``- E01`` alone read every
# renamed folder as a single movie and collapsed its episodes onto one target -
# the same shape of failure as the 2026-11-28 pass noted in the tests.
ABSOLUTE_EPISODE = re.compile(
    r"\s+-\s+E(?P<num>\d{1,4})(?:\s+\d{3,4}[pi])?$", re.IGNORECASE
)


def _season_map_path(options: Mapping[str, str]) -> Path:
    configured = options.get("MF_SEASON_MAP", "").strip()
    return Path(configured).expanduser() if configured else SEASON_MAP


def _absolute_number(name: str) -> int | None:
    """``"Bleach (2004) 1080p - E001.mkv"`` → ``1``; a movie name → ``None``.

    The renamed shape ``"Bleach (2004) - E001 1080p.mkv"`` answers ``1`` too.
    """
    match = ABSOLUTE_EPISODE.search(Path(name).stem)
    return int(match.group("num")) if match is not None else None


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

    for dir_name in sorted(by_dir):
        files = sorted(by_dir[dir_name], key=lambda m: m.path.name)
        season_ref = split_into_seasons.get(dir_name)
        title_year = parse.split_year(dir_name)
        match = franchise.resolve(title_year.base)
        clean = match.clean_title if match else title_year.base
        folder = naming.clone_folder(clean, title_year.year)

        episodes = [(m, parse.parse_season_episode(m.path.name)) for m in files]
        shows = [(m, ref) for m, ref in episodes if ref is not None]
        numbered: list[tuple] = []
        movies = []
        for media, ref in episodes:
            if ref is not None:
                continue
            number = _absolute_number(media.path.name)
            if number is None:
                movies.append(media)
            else:
                numbered.append((media, number))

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

        if numbered:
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


def _anime_items(
    numbered,
    title_year,
    map_entries,
    *,
    emit_nfo: bool,
    sorttitle: bool,
    season: int | None = None,
):
    """Absolute episodes of one folder, laid out in the anime library.

    ``season`` names the season of a folder the provider split off a multi-season
    show; its episodes restart at 1, so no snapshot can place them, and the
    season comes from the folder name instead. A show the snapshot knows keeps the
    snapshot's answer, because there the numbering is global and the map is the
    only thing that can split it.
    """
    show_title = parse.clean_show_title(title_year.base)
    folder = naming.clone_folder(show_title, title_year.year)
    show = seasonmap.find(map_entries, show_title, title_year.year)
    split = show is None and season is not None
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
    placed: list[tuple[tuple[int, int], int, object]] = []
    for media, number in numbered:
        if split and season is not None:
            season_no, episode = season, number
        else:
            season_no, episode = seasonmap.place(show, number)
        placed.append(((season_no, episode), number, media))
    specs: dict[int, NfoSpec] = {}
    if emit_nfo and show is not None:
        for season_no in sorted({season for (season, _), _, _ in placed}):
            overview = seasonmap.season_overview(show, season_no)
            if overview is not None:
                specs[season_no] = naming.season_spec(season_no, overview)
    elif show is None and emit_nfo:
        fallback = season if split and season is not None else 1
        overview = seasonmap.observed_overview(fallback, [number for _, number in numbered])
        specs = (
            {fallback: naming.season_spec(fallback, overview)}
            if overview is not None
            else {}
        )
    else:
        specs = {}
    for (season_no, episode), _number, media in placed:
        layout = naming.episode_layout(
            "anime",
            folder,
            season_no,
            episode,
            media.path.suffix.lower(),
            None,
            show_nfo=show_nfo,
            season_nfo=specs.get(season_no),
            emit_episode_nfo=emit_nfo,
            sorttitle=sorttitle,
        )
        yield _item(media, layout)

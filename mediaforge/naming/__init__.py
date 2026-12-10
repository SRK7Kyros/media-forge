"""Jellyfin-shaped target paths and NFO specs, built from a clean name.

One implementation, two callers (the plugins), so a naming rule can never drift
between them. Paths are relative to the library root; the reconciler joins them
with ``MF_CLONE_ROOT``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePath

from ..models import Library, NfoElement, NfoSpec, TargetPath
from . import derived, franchise, parse, sanitize, seasons
from .franchise import FranchiseMatch


@dataclass(frozen=True, slots=True)
class Layout:
    target: TargetPath
    nfos: tuple[tuple[PurePath, NfoSpec], ...]
    sort_title: str | None
    franchise: str | None
    order: tuple[int, ...] | None


def clone_folder(clean_title: str, year: int | None) -> str:
    """``("Iron Man", 2008)`` → ``"Iron Man (2008)"``."""
    title = sanitize.sanitize_component(sanitize.tidy(clean_title))
    if year is None:
        return title
    return f"{title} ({year})"


def movie_spec(
    match: FranchiseMatch | None,
    *,
    sorttitle: bool,
    set_enabled: bool,
    tmdb: int | None = None,
) -> NfoSpec | None:
    """``tmdb`` pins the item to one provider entry, for a film this tool derived.

    Jellyfin's XbmcMetadata reads a movie's provider ids from ``<tmdbid>`` (its
    movie element list carries ``imdb_id``/``imdbid``/``tmdbid``/``uniqueid``),
    and a measured scan identified the film from it even when the folder name was
    ambiguous.  A folder that states no id keeps a ``movie.nfo`` that asserts
    only what a franchise match already gave it, so nothing else changes.
    """
    elements: list[tuple[str, str]] = []
    if match is not None and sorttitle:
        elements.append(("sorttitle", franchise.sort_title(match)))
    if match is not None and set_enabled and match.set_name:
        elements.append(("set", match.set_name))
    if tmdb is not None:
        elements.append(("tmdbid", str(tmdb)))
    if not elements:
        return None
    return NfoSpec(kind="movie", elements=tuple(elements))


def episode_spec(
    season: int,
    episode: int,
    episode_end: int | None = None,
    *,
    meta: derived.AppendedEpisode | None = None,
    title: str | None = None,
) -> NfoSpec:
    """The ``.nfo`` beside one episode: its numbers, plus a range's last label.

    ``episodenumberend`` is what Jellyfin 12.4's ``EpisodeNfoParser`` maps onto
    ``IndexNumberEnd`` (``MediaBrowser.XbmcMetadata`` reads the element and calls
    ``set_IndexNumberEnd``; the installed binary carries both). It is the only
    way to state a span whose first label has four digits, because every
    multi-episode pattern in ``Emby.Naming``'s path parser caps the episode at
    three (``[0-9]{1,3}``) - see ``tests/test_streaming_community_multiepisode``.

    ``meta`` is an episode the provider has no number for - a main-chain special
    appended past the end of a season.  Its own TMDB entry supplies the title,
    plot, air date, runtime and TMDB id, and a measured TheTVDB snapshot supplies
    the episode's id at the coordinate the library words it in.  Jellyfin's
    ``BaseNfoParser`` reads ``<uniqueid type="...">`` and every field above
    (``MediaBrowser.XbmcMetadata``, ``TrySetProviderId``), so the item is named
    instead of rendering as a bare "Episode 29"; two ids mean whichever provider
    is switched on finds the episode.
    """
    elements: list[NfoElement] = [
        ("season", str(season)),
        ("episode", str(episode)),
    ]
    if episode_end is not None and episode_end > episode:
        elements.append(("episodenumberend", str(episode_end)))
    if meta is None and title:
        # Jellyfin's ``BaseNfoParser`` reads an episode's name from ``<title>``;
        # with the library's internet providers off, the NFO is the only place a
        # name can come from. The number and the name are decided separately: the
        # provider's label stays the item's coordinate, the title is what the file
        # actually holds (episode_titles.py).
        elements.append(("title", title))
    if meta is not None:
        elements.append(("title", meta.title))
        if meta.plot:
            elements.append(("plot", meta.plot))
        if meta.aired is not None:
            elements.append(("aired", meta.aired.isoformat()))
        if meta.runtime is not None:
            elements.append(("runtime", str(meta.runtime)))
        if meta.tvdb is not None:
            elements.append(("uniqueid", str(meta.tvdb), (("type", "tvdb"),)))
        if meta.tmdb is not None:
            elements.append(("uniqueid", str(meta.tmdb), (("type", "tmdb"),)))
    return NfoSpec(kind="episode", elements=tuple(elements))


def season_spec(season: int, overview: str) -> NfoSpec:
    """A season folder's ``season.nfo``: its number plus the true episode range.

    The text goes in both ``plot`` and ``overview``: Jellyfin's NFO parser only
    reads ``plot`` (``BaseNfoParser`` has no ``overview`` case and its saver
    writes ``plot``), so an ``overview``-only file is silently ignored and the
    provider prose wins.
    """
    return NfoSpec(
        kind="season",
        elements=(
            ("seasonnumber", str(season)),
            ("plot", overview),
            ("overview", overview),
        ),
    )


def tvshow_spec(
    match: FranchiseMatch | None,
    *,
    display_order: str | None,
    sorttitle: bool,
    empty: bool = False,
    tmdb: int | None = None,
) -> NfoSpec | None:
    """``empty`` asks for a ``tvshow.nfo`` that asserts nothing, which is the
    only way to displace a ``displayorder`` an earlier run wrote.

    ``tmdb`` pins the series to one provider entry. It is emitted **only** for a
    record whose season layout was derived and which owns its tile (no
    ``merge_into``), or one carrying ``"pin": true``
    (:attr:`mediaforge.naming.derived.DerivedRecord.tvshow_tmdb`); every other
    ``tvshow.nfo`` stays byte-identical, because a library-wide tag change would
    trigger a refresh nobody asked for and make the change unattributable.
    Jellyfin's XbmcMetadata reads a series' provider ids from ``<tmdbid>`` (its
    tvshow element list carries ``imdb_id``/``imdbid``/``tvdbid``/``tmdbid`` and
    no ``uniqueid``), so that is the element; the file is local metadata, which
    wins over the search that fails for these titles.
    """
    elements: list[tuple[str, str]] = []
    if match is not None and sorttitle:
        elements.append(("sorttitle", franchise.sort_title(match)))
    if display_order:
        elements.append(("displayorder", display_order))
    if tmdb is not None:
        elements.append(("tmdbid", str(tmdb)))
    if not elements and not empty:
        return None
    return NfoSpec(kind="tvshow", elements=tuple(elements))


def movie_layout(
    library: Library,
    folder: str,
    ext: str,
    match: FranchiseMatch | None,
    *,
    emit_nfo: bool = True,
    sorttitle: bool = True,
    set_enabled: bool = True,
    tmdb: int | None = None,
) -> Layout:
    """``Movies\\Iron Man (2008)\\Iron Man (2008).mkv`` + ``movie.nfo``.

    The mkv sits at the *tile root* with no season folder and no ``tvshow.nfo``,
    which is the one shape a mixed library reads as a Movie (measured 2026-12-10);
    ``tmdb`` writes the id that pins it.
    """
    component = sanitize.sanitize_component(folder)
    filename = component + ext
    nfos: list[tuple[PurePath, NfoSpec]] = []
    spec = (
        movie_spec(match, sorttitle=sorttitle, set_enabled=set_enabled, tmdb=tmdb)
        if emit_nfo
        else None
    )
    if spec is not None:
        nfos.append((PurePath(component, "movie.nfo"), spec))
    return Layout(
        target=TargetPath(library=library, relative=PurePath(component, filename)),
        nfos=tuple(nfos),
        sort_title=franchise.sort_title(match) if match and sorttitle else None,
        franchise=match.key if match else None,
        order=match.order if match else None,
    )


def episode_layout(
    library: Library,
    folder: str,
    season: int,
    episode: int,
    ext: str,
    match: FranchiseMatch | None,
    *,
    episode_end: int | None = None,
    episode_meta: derived.AppendedEpisode | None = None,
    episode_title: str | None = None,
    show_nfo: NfoSpec | None = None,
    season_nfo: NfoSpec | None = None,
    emit_episode_nfo: bool = False,
    sorttitle: bool = True,
) -> Layout:
    """``Shows\\The Flash (2014)\\Season 01\\The Flash (2014) - S01E01.mkv``.

    A file that holds a run of episodes keeps the run in its name
    (``S01E185-E188``) and in its NFO (``episodenumberend``): Jellyfin reads both,
    and only the NFO can carry a four-digit last label.

    An absolute-numbered anime episode also carries its season folder's
    ``season.nfo`` (the season's true episode range), which lands in the clone
    tree beside ``tvshow.nfo``.  ``episode_meta`` names an episode the provider
    cannot: see :func:`episode_spec`.
    """
    component = sanitize.sanitize_component(folder)
    season_dir = f"Season {season:02d}"
    label = f"S{season:02d}E{episode:02d}"
    if episode_end is not None and episode_end > episode:
        label += f"-E{episode_end:02d}"
    filename = f"{component} - {label}{ext}"
    nfos: list[tuple[PurePath, NfoSpec]] = []
    if emit_episode_nfo:
        nfo_name = PurePath(filename).stem + ".nfo"
        nfos.append(
            (
                PurePath(component, season_dir, nfo_name),
                episode_spec(season, episode, episode_end, meta=episode_meta, title=episode_title),
            )
        )
    if season_nfo is not None:
        nfos.append((PurePath(component, season_dir, "season.nfo"), season_nfo))
    if show_nfo is not None:
        nfos.append((PurePath(component, "tvshow.nfo"), show_nfo))
    return Layout(
        target=TargetPath(library=library, relative=PurePath(component, season_dir, filename)),
        nfos=tuple(nfos),
        sort_title=franchise.sort_title(match) if match and sorttitle else None,
        franchise=match.key if match else None,
        order=match.order if match else None,
    )


__all__ = [
    "Layout",
    "clone_folder",
    "episode_layout",
    "episode_spec",
    "franchise",
    "movie_layout",
    "parse",
    "sanitize",
    "season_spec",
    "seasons",
    "tvshow_spec",
]

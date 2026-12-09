"""Absolute-numbered anime that lands inside the streaming-community tree.

The downloader writes ``<Folder> <res> - E001.mkv`` for its anime runs. Every
such folder used to be planned as a movie: one link from E001 and one collision
warning per remaining episode, 681 files dropped in a single pass on 2026-11-28.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePath

from mediaforge.models import MediaFile
from mediaforge.plugin_api import PlanContext
from mediaforge.plugin_loader import load_plugins

from .conftest import PLUGIN_DIR


def _media(folder: str, name: str, ino: int) -> MediaFile:
    return MediaFile(
        path=Path("D:/Shows/streaming-community") / folder / name,
        relpath=PurePath(folder, name),
        size=4096,
        mtime_ns=0,
        dev=1,
        ino=ino,
        root_id="shows",
    )


def _plan(*media: MediaFile, options: dict[str, str] | None = None):
    plugin = next(
        entry for entry in load_plugins(PLUGIN_DIR) if entry.plugin_id == "streaming_community"
    )
    assert plugin.ok, plugin.error
    ctx = PlanContext(
        root_id="shows",
        root_path=Path("D:/Shows/streaming-community"),
        files=media,
        dirs=(),
        options=options or {},
    )
    return list(plugin.module.plan(ctx))


def test_absolute_episodes_go_to_the_anime_library() -> None:
    items = _plan(
        _media("Bleach (2004)", "Bleach (2004) 1080p - E001.mkv", 1),
        _media("Bleach (2004)", "Bleach (2004) 1080p - E002.mkv", 2),
    )

    assert [item.target.library for item in items] == ["anime", "anime"]
    assert [item.target.relative.name for item in items] == [
        "Bleach (2004) - S01E01.mkv",
        "Bleach (2004) - S01E02.mkv",
    ]


def test_a_mixed_folder_of_both_name_orders_plans_every_episode() -> None:
    """The resolution moved after the label on 2026-12-05; both shapes are one episode.

    A library migrated mid-run holds both orders at once, and anchoring the
    episode on the end of the name read every renamed file as a movie.
    """
    items = _plan(
        _media("Bleach (2004)", "Bleach (2004) 1080p - E003.mkv", 3),
        _media("Bleach (2004)", "Bleach (2004) - E004 1080p.mkv", 4),
        _media("Bleach (2004)", "Bleach (2004) 720p - E001.mkv", 1),
        _media("Bleach (2004)", "Bleach (2004) - E002 720p.mkv", 2),
    )

    assert [item.target.library for item in items] == ["anime"] * 4
    assert sorted(item.target.relative.name for item in items) == [
        "Bleach (2004) - S01E01.mkv",
        "Bleach (2004) - S01E02.mkv",
        "Bleach (2004) - S01E03.mkv",
        "Bleach (2004) - S01E04.mkv",
    ]


def test_a_mapped_show_keeps_its_arc_seasons() -> None:
    items = _plan(_media("One Piece (1999)", "One Piece (1999) 1080p - E0700.mkv", 1))

    assert items[0].target.relative == (
        PurePath("One Piece (1999)")
        / "Season 17"
        / "One Piece (1999) - S17E700.mkv"
    )


def test_an_unmapped_show_asserts_absolute_display_order() -> None:
    items = _plan(_media("Bleach (2004)", "Bleach (2004) 1080p - E001.mkv", 1))

    show_nfo = next(spec for path, spec in items[0].nfos if path.name == "tvshow.nfo")
    assert dict(show_nfo.elements)["displayorder"] == "absolute"


def test_a_season_episode_folder_stays_in_shows() -> None:
    items = _plan(
        _media("The Flash (2014)", "The Flash (2014) 1080p - S01E01.mkv", 1),
    )

    assert items[0].target.library == "shows"
    assert items[0].target.relative.name == "The Flash (2014) - S01E01.mkv"


def test_a_real_movie_is_still_one_movie() -> None:
    items = _plan(_media("Iron Man (2008)", "Iron Man (2008) 1080p.mkv", 1))

    assert len(items) == 1
    assert items[0].target.library == "movies"
    assert items[0].target.relative.name == "Iron Man (2008).mkv"


def test_a_numbered_sibling_joins_its_show_as_the_next_season() -> None:
    items = _plan(
        _media("My Hero Academia (2016)", "My Hero Academia (2016) 1080p - E01.mkv", 1),
        _media("My Hero Academia 2 (2017)", "My Hero Academia 2 (2017) 1080p - E01.mkv", 2),
        _media("My Hero Academia 2 (2017)", "My Hero Academia 2 (2017) 1080p - E02.mkv", 3),
    )

    folder = PurePath("My Hero Academia (2016)")
    assert [item.target.relative for item in items] == [
        folder / "Season 01" / "My Hero Academia (2016) - S01E01.mkv",
        folder / "Season 02" / "My Hero Academia (2016) - S02E01.mkv",
        folder / "Season 02" / "My Hero Academia (2016) - S02E02.mkv",
    ]


def test_a_split_show_does_not_assert_absolute_display_order(tmp_path: Path) -> None:
    document = tmp_path / "anime_derived.json"
    document.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": [
                    {
                        "folder": "Nana (2006)",
                        "tmdb": 1,
                        "base": 0,
                        "files": 1,
                        "seasons": [[1, 50]],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    items = _plan(
        _media("My Hero Academia (2016)", "My Hero Academia (2016) 1080p - E01.mkv", 1),
        _media("My Hero Academia 2 (2017)", "My Hero Academia 2 (2017) 1080p - E01.mkv", 2),
        _media("My Hero Academia 2 (2017)", "My Hero Academia 2 (2017) 1080p - E02.mkv", 3),
        options={"MF_ANIME_DERIVED": str(document)},
    )

    for item in items:
        show_nfo = next(spec for path, spec in item.nfos if path.name == "tvshow.nfo")
        assert "displayorder" not in dict(show_nfo.elements)


def test_a_one_video_numbered_folder_stays_its_own_show() -> None:
    items = _plan(
        _media("Gintama (2006)", "Gintama (2006) 1080p - E01.mkv", 1),
        _media("Gintama (2006)", "Gintama (2006) 1080p - E02.mkv", 2),
        _media("Gintama 2 (2017)", "Gintama 2 (2017) 1080p - E01.mkv", 3),
    )

    assert items[2].target.relative == (
        PurePath("Gintama 2 (2017)") / "Season 01" / "Gintama 2 (2017) - S01E01.mkv"
    )

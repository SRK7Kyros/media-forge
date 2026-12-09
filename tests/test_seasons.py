"""The anime season map: snapshot data, boundary arithmetic, plugin placement."""

from __future__ import annotations

import json
from pathlib import Path, PurePath

import pytest

from mediaforge import anime_map
from mediaforge.models import MediaFile
from mediaforge.naming import seasons
from mediaforge.plugin_api import PlanContext
from mediaforge.plugin_loader import load_plugins

from .conftest import PLUGIN_DIR, REPO

MAP_FILE = PLUGIN_DIR / "anime_seasons.json"
SHOW = Path("One Piece (ITA) (1999)")


def _show() -> seasons.ShowSeasons:
    entry = seasons.find(seasons.load(MAP_FILE), "One Piece", 1999)
    assert entry is not None
    return entry


def _entries(shows: object) -> tuple[seasons.ShowSeasons, ...]:
    return seasons.parse({"shows": shows})


def _spans(*pairs: tuple[int, int]) -> dict[str, object]:
    return {"title": "X", "mode": "absolute", "seasons": [list(pair) for pair in pairs]}


def _media(number: int) -> MediaFile:
    name = f"One Piece (ITA) (1999) - {number}.mp4"
    return MediaFile(
        path=SHOW / name,
        relpath=PurePath(SHOW.name, name),
        size=4096,
        mtime_ns=0,
        dev=1,
        ino=number,
        root_id="anime",
    )


@pytest.mark.parametrize(
    ("absolute", "expected"),
    [
        (1, (1, 1)),
        (61, (1, 61)),
        (62, (2, 62)),
        (692, (16, 692)),
        (693, (17, 693)),
        (700, (17, 700)),
        (748, (17, 748)),
        (749, (18, 749)),
        (803, (18, 803)),
        (804, (19, 804)),
        (850, (19, 850)),
        (1180, (23, 1180)),
        (1181, None),
        (0, None),
    ],
)
def test_one_piece_places_absolute_numbers_in_arc_seasons(
    absolute: int, expected: tuple[int, int] | None
) -> None:
    assert _show().resolve(absolute) == expected


def test_the_shipped_map_partitions_the_whole_run() -> None:
    show = _show()
    assert [span.season for span in show.seasons] == list(range(1, 24))
    assert show.episode_count == 1180
    assert all(show.resolve(number) is not None for number in range(1, 1181))


def test_per_season_mode_restarts_at_one_inside_every_season() -> None:
    entry = _entries([{"title": "X", "mode": "per_season", "seasons": [[1, 61], [2, 16]]}])[0]
    assert entry.resolve(61) == (1, 61)
    assert entry.resolve(62) == (2, 1)
    assert entry.resolve(77) == (2, 16)
    assert entry.resolve(78) is None


def test_a_known_year_must_agree_and_an_unknown_one_may() -> None:
    entries = seasons.load(MAP_FILE)
    assert seasons.find(entries, "one piece", 1999) is not None
    assert seasons.find(entries, "One Piece (ITA)", 1999) is None
    assert seasons.find(entries, "One Piece", 2023) is None
    assert seasons.find(entries, "Nana", 2006) is None


def test_a_missing_map_file_maps_nothing(tmp_path: Path) -> None:
    assert seasons.load(tmp_path / "absent.json") == ()


@pytest.mark.parametrize(
    "document",
    [
        [],
        {"shows": {}},
        {"shows": [{"title": "", "mode": "absolute", "seasons": [[1, 1]]}]},
        {"shows": [{"title": "X", "mode": "aired", "seasons": [[1, 1]]}]},
        {"shows": [{"title": "X", "mode": "absolute", "seasons": []}]},
        {"shows": [{"title": "X", "mode": "absolute", "seasons": [[0, 12]]}]},
        {"shows": [{"title": "X", "mode": "absolute", "seasons": [[1, 0]]}]},
        {"shows": [{"title": "X", "mode": "absolute", "seasons": [[1, 12], [1, 3]]}]},
        {"shows": [{"title": "X", "mode": "absolute", "seasons": [[3, 12], [2, 3]]}]},
        {"shows": [{"title": "X", "mode": "absolute", "seasons": [[1, "12"]]}]},
        {"shows": [{"title": "X", "mode": "absolute", "seasons": [[1, 12, 3]]}]},
        {"shows": [_spans((1, 12)), _spans((1, 12))]},
    ],
)
def test_a_contradictory_map_is_refused(document: object) -> None:
    with pytest.raises(seasons.SeasonMapError):
        seasons.parse(document)


def test_a_broken_file_is_refused_with_the_file_name(tmp_path: Path) -> None:
    path = tmp_path / "anime_seasons.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(seasons.SeasonMapError, match="anime_seasons.json"):
        seasons.load(path)


def _plan(options: dict[str, str]):
    plugin = next(entry for entry in load_plugins(PLUGIN_DIR) if entry.plugin_id == "animeunity")
    assert plugin.ok, plugin.error
    ctx = PlanContext(
        root_id="anime",
        root_path=Path("D:/Shows/animeunity"),
        files=(_media(700), _media(701)),
        dirs=(),
        options=options,
    )
    return list(plugin.module.plan(ctx))


def _split_media(folder: str, number: int) -> MediaFile:
    name = f"{folder} - {number:02d}.mp4"
    return MediaFile(
        path=Path(folder) / name,
        relpath=PurePath(folder, name),
        size=4096,
        mtime_ns=0,
        dev=1,
        ino=1000 + number,
        root_id="anime",
    )


def test_a_numbered_sibling_becomes_the_next_season_of_its_base(tmp_path: Path) -> None:
    plugin = next(entry for entry in load_plugins(PLUGIN_DIR) if entry.plugin_id == "animeunity")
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
    ctx = PlanContext(
        root_id="anime",
        root_path=Path("D:/Shows/animeunity"),
        files=(
            _split_media("My Hero Academia (2016)", 1),
            _split_media("My Hero Academia 2 (2017)", 1),
            _split_media("My Hero Academia 2 (2017)", 2),
        ),
        dirs=(),
        options={"MF_ANIME_DERIVED": str(document)},
    )

    items = list(plugin.module.plan(ctx))
    folder = PurePath("My Hero Academia (2016)")
    assert [item.target.relative for item in items] == [
        folder / "Season 01" / "My Hero Academia (2016) - S01E01.mp4",
        folder / "Season 02" / "My Hero Academia (2016) - S02E01.mp4",
        folder / "Season 02" / "My Hero Academia (2016) - S02E02.mp4",
    ]
    for item in items:
        show_nfo = next(spec for path, spec in item.nfos if path.name == "tvshow.nfo")
        assert "displayorder" not in dict(show_nfo.elements)


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, "Season 17/One Piece (1999) - S17E700.mp4"),
        ({"MF_ANIME_SINGLE_SEASON": "true"}, "Season 01/One Piece (1999) - S01E700.mp4"),
        ({"MF_NFO_ENABLED": "false"}, "Season 17/One Piece (1999) - S17E700.mp4"),
    ],
)
def test_the_plugin_places_mapped_shows_in_seasons(
    options: dict[str, str], expected: str
) -> None:
    items = _plan(options)
    assert items[0].target.relative == PurePath("One Piece (1999)") / PurePath(expected)


def test_the_plugin_drops_the_absolute_display_order_only_for_mapped_shows() -> None:
    mapped = _plan({})[0]
    assert {path.name for path, _ in mapped.nfos} == {
        "One Piece (1999) - S17E700.nfo",
        "season.nfo",
        "tvshow.nfo",
    }
    assert "displayorder" not in dict(mapped.nfos[2][1].elements)

    flat = _plan({"MF_ANIME_SINGLE_SEASON": "true"})[0]
    flat_specs = {path.name: spec for path, spec in flat.nfos}
    assert flat_specs["One Piece (1999) - S01E700.nfo"] is not None
    assert flat_specs["season.nfo"] is not None
    assert dict(flat_specs["tvshow.nfo"].elements)["displayorder"] == "absolute"


def test_a_mapped_show_keeps_its_tvshow_nfo_when_sorttitle_is_off() -> None:
    mapped = _plan({"MF_NFO_SORTTITLE": "false"})[0]
    assert "tvshow.nfo" in {path.name for path, _ in mapped.nfos}


def test_mf_season_map_points_the_plugin_at_another_file(tmp_path: Path) -> None:
    """The shipped map is a snapshot beside the plugin, not a config file.

    A user with a different provider layout (or a show the snapshot does not
    know) must be able to supply the map without editing the installed package.
    """
    other = tmp_path / "seasons.json"
    other.write_text(
        '{"shows": [{"title": "One Piece", "year": 1999, "mode": "absolute",'
        ' "seasons": [[1, 1], [2, 700]]}]}',
        encoding="utf-8",
    )

    items = _plan({"MF_SEASON_MAP": str(other)})
    assert items[0].target.relative == PurePath("One Piece (1999)") / PurePath(
        "Season 02/One Piece (1999) - S02E700.mp4"
    )

    # A configured file that does not exist degrades to "map nothing" - the
    # plugin is a planner, and refusing to run would strand a whole root.
    flat = _plan({"MF_SEASON_MAP": str(tmp_path / "absent.json")})
    assert flat[0].target.relative == PurePath("One Piece (1999)") / PurePath(
        "Season 01/One Piece (1999) - S01E700.mp4"
    )


# The map below is generated: see "Anime season layout" in README.md.

FIXTURE = anime_map.default_fixture_path(REPO)


def _fixture() -> anime_map.Fixture:
    return anime_map.load_fixture(FIXTURE)


def test_the_fixture_tiles_1_to_1180_with_no_gap_or_reorder() -> None:
    fixture = _fixture()
    assert [snapshot.season for snapshot in fixture.seasons] == list(range(1, 24))
    assert anime_map.absolute_numbers(fixture) == list(range(1, 1181))
    assert (
        sum(len(snapshot.episodes) for snapshot in fixture.seasons)
        == 1180
        == fixture.number_of_episodes
    )
    for snapshot in fixture.seasons:
        assert len(snapshot.episodes) == fixture.tmdb_counts[snapshot.season]


def test_the_generator_matches_the_committed_map_byte_for_byte() -> None:
    assert anime_map.render(anime_map.build_document(_fixture())) == MAP_FILE.read_bytes()


@pytest.mark.parametrize(
    "document",
    [
        {"show": {}, "seasons": []},
        {"show": {"first_air_date": "1999-10-20"}, "seasons": []},
        {
            "show": {"first_air_date": "1999-10-20"},
            "seasons": [{"season_number": 0, "episode_numbers": [1]}],
        },
        {
            "show": {"first_air_date": "1999-10-20"},
            "seasons": [{"season_number": 1, "episode_numbers": ["1"]}],
        },
    ],
)
def test_a_broken_fixture_is_refused(document: object) -> None:
    with pytest.raises(anime_map.FixtureError):
        anime_map.parse_fixture(document)


def test_a_live_fetch_projects_to_the_fixture_tuples() -> None:
    key = anime_map.tmdb_api_key(REPO)
    if not key:
        pytest.skip("MF_TMDB_API_KEY is absent")
    if anime_map.is_offline(REPO):
        pytest.skip("MF_OFFLINE is set")
    live = anime_map.parse_fixture(anime_map.fetch_fixture(key, fetched="live"))
    assert anime_map.fixture_tuples(live) == anime_map.fixture_tuples(_fixture())

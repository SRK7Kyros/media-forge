"""The derived anime layout: identity from ids, offset from the snapshot, never a guess.

The fixtures are small hand-written snapshot documents and TMDB structures in the
shapes the real ones actually have, because the rules under test are about
*placement* - which TMDB episode a folder's first file becomes - and about what
the command does when the snapshot, TMDB and MAL do not agree.
``docs/anime-fold-plan-2026-12-08.csv`` is the measured ground truth for the live
tree; these cases pin the mechanism that reproduces it.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from mediaforge import (
    anibridge,
    anime_identity,
    anime_layout,
    jikan,
    title_match,
    tmdb_structure,
    tvdb_specials,
)
from mediaforge.naming import derived, films


def facts(
    mal_id: int,
    title: str,
    *,
    english: str | None = None,
    kind: str | None = "TV",
    episodes: int | None = 4,
    first: date | None = date(2020, 1, 1),
    last: date | None = date(2020, 1, 22),
) -> jikan.Facts:
    return jikan.Facts(
        mal_id=mal_id,
        title=title,
        title_english=english,
        type=kind,
        episodes=episodes,
        aired_from=first,
        aired_to=last,
        relations=(),
    )


def season(number: int, start: date, count: int) -> tuple[tmdb_structure.Episode, ...]:
    return tuple(
        tmdb_structure.Episode(
            season=number, number=index + 1, air=start + timedelta(days=7 * index)
        )
        for index in range(count)
    )


def titan_show(show_id: int = 100) -> tmdb_structure.Show:
    """Four episodes in S01 and three in S02, one week apart, in season order."""
    episodes = season(1, date(2020, 1, 1), 4) + season(2, date(2021, 1, 1), 3)
    return tmdb_structure.Show(
        id=show_id, name="Titan", first_air=date(2020, 1, 1), episodes=episodes
    )


def flat_show(
    count: int, start: date = date(2025, 4, 7), show_id: int = 200
) -> tmdb_structure.Show:
    """One continuous TMDB season, as the provider files a broadcast split."""
    return tmdb_structure.Show(
        id=show_id,
        name="Vigilante",
        first_air=start,
        episodes=season(1, start, count),
    )


class FakeStructure:
    """A :class:`anime_layout.Structure` over fixed shows."""

    def __init__(self, shows: dict[int, tmdb_structure.Show]) -> None:
        self.shows = shows
        self.read = 0

    def show(self, show_id: int) -> tmdb_structure.Show:
        self.read += 1
        return self.shows[show_id]


def snapshot(nodes: dict[str, object], digest: str = "test") -> anibridge.Snapshot:
    document = {"$meta": {"schema_version": "3.0.3", "generated_on": "2026-11-22"}, **nodes}
    return anibridge.parse(document, sha256=digest, source="snapshot")


def release(
    folder: str,
    mal_id: int,
    files: int,
    *,
    first: date | None = date(2020, 1, 1),
    last: date | None = None,
    kind: str | None = "TV",
    relations: tuple[tuple[str, int], ...] = (),
) -> anime_layout.Release:
    labels = tuple(range(1, files + 1))
    edges = tuple(
        jikan.Relation(kind=relation, mal_id=other, type=None, name="")
        for relation, other in relations
    )
    return anime_layout.Release(
        folder,
        jikan.Facts(
            mal_id=mal_id,
            title="Titan",
            title_english=None,
            type=kind,
            episodes=files,
            aired_from=first,
            aired_to=last,
            relations=edges,
        ),
        files,
        labels,
    )


def rows_by_folder(layout: anime_layout.Layout) -> dict[str, anime_layout.Row]:
    return {row.folder: row for row in layout.rows}


def test_parse_show_keeps_tmdb_seasons_and_air_dates() -> None:
    body = {
        "id": 100,
        "name": "Titan",
        "first_air_date": "2020-01-01",
        "seasons": [
            {"season_number": 0, "episode_count": 3},
            {"season_number": 1, "episode_count": 2},
            {"season_number": 2, "episode_count": 1},
        ],
    }
    payloads = {
        1: {
            "episodes": [
                {"episode_number": 1, "air_date": "2020-01-01"},
                {"episode_number": 2, "air_date": "2020-01-08"},
            ]
        },
        2: {"episodes": [{"episode_number": 1, "air_date": "2021-01-01"}]},
    }
    show = tmdb_structure.parse_show(body, payloads, show_id=100)
    assert show.seasons == ((1, 2), (2, 1))
    assert show.episodes[1].air == date(2020, 1, 8)
    assert show.episodes[2].season == 2


def test_parse_show_refuses_a_season_that_disagrees_with_its_count() -> None:
    body = {
        "id": 100,
        "name": "Titan",
        "seasons": [{"season_number": 1, "episode_count": 3}],
    }
    with pytest.raises(tmdb_structure.TmdbError, match="lists 3 episodes"):
        tmdb_structure.parse_show(
            body, {1: {"episodes": [{"episode_number": 1, "air_date": "2020-01-01"}]}}, show_id=100
        )


def test_parse_facts_keeps_the_chain_and_the_aired_span() -> None:
    payload = {
        "data": {
            "mal_id": 2,
            "title": "Titan Season 2",
            "title_english": "Titan 2",
            "type": "TV",
            "episodes": 3,
            "aired": {"from": "2021-01-01T00:00:00+00:00", "to": "2021-01-15"},
            "relations": [
                {"relation": "Prequel", "entry": [{"mal_id": 1, "type": "tv", "name": "Titan"}]}
            ],
        }
    }
    parsed = jikan.parse_facts(payload, mal_id=2)
    assert parsed.episodes == 3
    assert parsed.aired_from == date(2021, 1, 1)
    assert [relation.mal_id for relation in parsed.relations] == [1]


def test_parse_facts_refuses_an_answer_for_another_entry() -> None:
    payload = {"data": {"mal_id": 9, "title": "Titan", "type": "TV"}}
    with pytest.raises(jikan.JikanError, match="asked for 2"):
        jikan.parse_facts(payload, mal_id=2)


def test_a_piece_parses_every_shape_the_snapshot_uses() -> None:
    plain = anibridge._piece("1-12", "17-28")
    assert (plain.source, plain.targets, plain.stride) == ((1, 12), ((17, 28),), 1)

    open_ended = anibridge._piece("1156-", "1156-")
    assert open_ended.source == (1156, None)
    assert open_ended.width is None

    blocks = anibridge._piece("1-15", "1-15,17-22,24-26")
    assert blocks.targets == ((1, 15), (17, 22), (24, 26))

    spread = anibridge._piece("1-3", "1-12|-4")
    assert spread.stride == -4
    assert spread.defect is None

    grouped = anibridge._piece("1-50", "1-25|2")
    assert grouped.stride == 2
    assert grouped.defect is None


def test_a_piece_whose_widths_disagree_is_a_defect_not_a_mapping() -> None:
    piece = anibridge._piece("1-3", "1-5")
    assert piece.defect is not None
    with pytest.raises(anibridge.EdgeError, match="do not fill"):
        piece.target(1)


def test_a_null_target_is_explicitly_unmapped() -> None:
    piece = anibridge._piece("1-3", None)
    assert piece.unmapped


def test_window_places_a_folder_by_its_snapshot_edge() -> None:
    table = snapshot({"mal:2": {"tmdb_show:100:s2": {"1-3": "1-3"}}})
    window = table.window(2, titan_show(), (1, 2, 3))
    assert (window.season, window.base) == (2, 4)


def test_window_refuses_labels_outside_the_edge() -> None:
    table = snapshot({"mal:2": {"tmdb_show:100:s2": {"1-3": "1-3"}}})
    with pytest.raises(anibridge.EdgeError, match="outside"):
        table.window(2, titan_show(), (1, 2, 3, 4))


def test_window_composes_two_season_edges_for_one_folder() -> None:
    show = tmdb_structure.Show(
        id=100,
        name="Titan",
        first_air=date(2020, 1, 1),
        episodes=season(1, date(2020, 1, 1), 4) + season(2, date(2021, 1, 1), 3),
    )
    table = snapshot(
        {
            "mal:2": {
                "tmdb_show:100:s1": {"1-4": "1-4"},
                "tmdb_show:100:s2": {"5-7": "1-3"},
            }
        }
    )
    window = table.window(2, show, (1, 2, 3, 4, 5, 6, 7))
    assert (window.season, window.base, window.last) == (1, 0, 7)


def test_an_s0_edge_is_a_special_not_a_window() -> None:
    table = snapshot({"mal:2": {"tmdb_show:100:s0": {"1-1": "36-36"}}})
    with pytest.raises(anibridge.SpecialEntry):
        table.window(2, titan_show(), (1,))


def finale_show() -> tmdb_structure.Show:
    """Titan plus the finale special TMDB files in Season 00."""
    base = titan_show()
    return tmdb_structure.Show(
        id=base.id,
        name=base.name,
        first_air=base.first_air,
        episodes=base.episodes,
        specials=(
            tmdb_structure.Episode(
                season=0,
                number=36,
                air=date(2021, 1, 15),
                title="The Final Chapters Special (1)",
                plot="The last stand.",
                runtime=61,
                tmdb=4271770,
            ),
        ),
    )


def finale_layout(
    relations: tuple[tuple[str, int], ...] = (("Prequel", 2),),
) -> anime_layout.Layout:
    structure = FakeStructure({100: finale_show()})
    table = snapshot(
        {
            "mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}},
            "mal:2": {"tmdb_show:100:s2": {"1-3": "1-3"}},
            "mal:3": {"tmdb_show:100:s0": {"1": "36"}},
        }
    )
    return anime_layout.derive(
        (
            release("Titan (2020)", 1, 4),
            release("Titan 2 (2021)", 2, 3, first=date(2021, 1, 1), last=date(2021, 1, 15)),
            release(
                "Titan Final Chapters (2021)",
                3,
                1,
                first=date(2021, 1, 15),
                kind="TV Special",
                relations=relations,
            ),
        ),
        table,
        structure,
    )


def test_a_main_chain_special_appends_after_the_season_it_continues() -> None:
    layout = finale_layout()
    entries = {entry["folder"]: entry for entry in layout.entries}
    assert [tile.show.total for tile in layout.tiles] == [8]
    assert entries["Titan (2020)"]["seasons"] == [[1, 4], [2, 4]]
    special = entries["Titan Final Chapters (2021)"]
    assert special["base"] == 7
    assert special["files"] == 1
    assert special["merge_into"] == "Titan (2020)"
    assert special["evidence"] == "append"
    assert special["appended"] == [
        {
            "season": 2,
            "episode": 4,
            "title": "The Final Chapters Special (1)",
            "plot": "The last stand.",
            "aired": "2021-01-15",
            "runtime": 61,
            "tmdb": 4271770,
        }
    ]
    row = rows_by_folder(layout)["Titan Final Chapters (2021)"]
    assert row.status == "folded"
    assert row.where == "S02E04"
    assert "appends to 'Titan (2020)'" in row.detail


def test_a_special_with_no_main_chain_relation_stays_in_specials() -> None:
    layout = finale_layout(relations=())
    entries = {entry["folder"]: entry for entry in layout.entries}
    assert "Titan Final Chapters (2021)" not in entries
    assert entries["Titan (2020)"]["seasons"] == [[1, 4], [2, 3]]
    row = rows_by_folder(layout)["Titan Final Chapters (2021)"]
    assert row.status == "single"
    assert row.detail.endswith("so it stays in Specials")


def test_a_chain_special_whose_predecessor_is_not_last_is_refused() -> None:
    structure = FakeStructure({100: finale_show()})
    table = snapshot(
        {
            "mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}},
            "mal:2": {"tmdb_show:100:s2": {"1-3": "1-3"}},
            "mal:3": {"tmdb_show:100:s0": {"1": "36"}},
        }
    )
    layout = anime_layout.derive(
        (
            release("Titan (2020)", 1, 4),
            release("Titan 2 (2021)", 2, 3, first=date(2021, 1, 1), last=date(2021, 1, 15)),
            release(
                "Titan Final Chapters (2021)",
                3,
                1,
                first=date(2021, 1, 15),
                kind="TV Special",
                relations=(("Prequel", 1),),
            ),
        ),
        table,
        structure,
    )
    row = rows_by_folder(layout)["Titan Final Chapters (2021)"]
    assert row.status == "refused"
    assert "not the last release placed" in row.detail


def finale_two_halves_show() -> tmdb_structure.Show:
    """Titan plus an s0 block of two: TMDB files the finale as S00E36 and E37."""
    base = finale_show()
    return replace(
        base,
        specials=(
            *base.specials,
            tmdb_structure.Episode(
                season=0,
                number=37,
                air=date(2021, 2, 1),
                title="The Final Chapters Special (2)",
                plot="The very last stand.",
                runtime=85,
                tmdb=4271771,
            ),
        ),
    )


def anilist_release(folder: str, anilist: int, files: int = 1) -> anime_layout.Release:
    """A folder whose page states an AniList id and no MAL one."""
    return anime_layout.Release(
        folder,
        None,
        files,
        tuple(range(1, files + 1)),
        (),
        None,
        f"anilist:{anilist}",
        anilist_id=anilist,
    )


def test_the_second_half_of_an_s0_block_appends_after_the_first() -> None:
    """A title MAL files once and AniList twice has no relation to follow."""
    table = snapshot(
        {
            "mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}},
            "mal:2": {"tmdb_show:100:s2": {"1-3": "1-3"}},
            "mal:3": {"tmdb_show:100:s0": {"1": "36"}},
            "anilist:999": {"tmdb_show:100:s0": {"1": "37"}},
        }
    )
    layout = anime_layout.derive(
        (
            release("Titan (2020)", 1, 4),
            release("Titan 2 (2021)", 2, 3, first=date(2021, 1, 1), last=date(2021, 1, 15)),
            release(
                "Titan Final Chapters Special 1 (2021)",
                3,
                1,
                first=date(2021, 1, 15),
                kind="TV Special",
                relations=(("Prequel", 2),),
            ),
            anilist_release("Titan Final Chapters Special 2 (2021)", 999),
        ),
        table,
        FakeStructure({100: finale_two_halves_show()}),
    )
    entries = {entry["folder"]: entry for entry in layout.entries}
    assert [tile.show.total for tile in layout.tiles] == [9]
    assert entries["Titan (2020)"]["seasons"] == [[1, 4], [2, 5]]
    second = entries["Titan Final Chapters Special 2 (2021)"]
    assert (second["base"], second["files"]) == (8, 1)
    assert second["mal"] is None
    assert second["anilist"] == 999
    assert second["evidence"] == "append"
    assert second["appended"] == [
        {
            "season": 2,
            "episode": 5,
            "title": "The Final Chapters Special (2)",
            "plot": "The very last stand.",
            "aired": "2021-02-01",
            "runtime": 85,
            "tmdb": 4271771,
        }
    ]
    row = rows_by_folder(layout)["Titan Final Chapters Special 2 (2021)"]
    assert row.status == "folded"
    assert row.where == "S02E05"
    assert "the second half of a block" in row.detail


def test_the_second_half_alone_stays_in_specials() -> None:
    """No first half placed means no block to continue, so the folder is not guessed."""
    table = snapshot(
        {
            "mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}},
            "mal:2": {"tmdb_show:100:s2": {"1-3": "1-3"}},
            "anilist:999": {"tmdb_show:100:s0": {"1": "37"}},
        }
    )
    layout = anime_layout.derive(
        (
            release("Titan (2020)", 1, 4),
            release("Titan 2 (2021)", 2, 3, first=date(2021, 1, 1), last=date(2021, 1, 15)),
            anilist_release("Titan Final Chapters Special 2 (2021)", 999),
        ),
        table,
        FakeStructure({100: finale_two_halves_show()}),
    )
    assert "Titan Final Chapters Special 2 (2021)" not in {
        entry["folder"] for entry in layout.entries
    }
    row = rows_by_folder(layout)["Titan Final Chapters Special 2 (2021)"]
    assert row.status == "single"
    assert row.detail.startswith("no MAL entry (AniList 999)")
    assert row.detail.endswith("so it stays in Specials")


def test_the_two_providers_never_lend_each_other_a_season_0_number() -> None:
    """AoT: TVDB numbers the Final Chapters in s4 while TVDB s0 36-37 is a pair
    TMDB calls s0 33-34.  Each id must come from its own provider's edge."""
    table = snapshot(
        {
            "mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}},
            "mal:2": {"tmdb_show:100:s2": {"1-3": "1-3"}},
            # The Final Chapters: TMDB's own s0 episodes, TVDB's s4 29-30.
            "mal:51535": {
                "tmdb_show:100:s0": {"1": "36"},
                "tvdb_show:900:s4": {"1-2": "29-30"},
            },
            "anilist:162314": {
                "tmdb_show:100:s0": {"1": "37"},
                "tvdb_show:900:s4": {"1": "30"},
            },
            # The decoy: a folder whose TVDB s0 36-37 TMDB calls s0 33-34.
            "mal:49627": {
                "tmdb_show:100:s0": {"1-2": "33-34"},
                "tvdb_show:900:s0": {"1-2": "36-37"},
            },
        }
    )
    measured = tvdb_specials.Table(
        rows={(900, 4, 29): 9564553, (900, 4, 30): 9644229},
        source="test",
        measured="2026-12-09",
    )
    layout = anime_layout.derive(
        (
            release("Titan (2020)", 1, 4),
            release("Titan 2 (2021)", 2, 3, first=date(2021, 1, 1), last=date(2021, 1, 15)),
            release(
                "Titan Final Chapters Special 1 (2021)",
                51535,
                1,
                first=date(2021, 1, 15),
                kind="TV Special",
                relations=(("Prequel", 2),),
            ),
            anilist_release("Titan Final Chapters Special 2 (2021)", 162314),
        ),
        table,
        FakeStructure({100: finale_two_halves_show()}),
        tvdb=measured,
    )
    entries = {entry["folder"]: entry for entry in layout.entries}
    first = entries["Titan Final Chapters Special 1 (2021)"]["appended"][0]
    second = entries["Titan Final Chapters Special 2 (2021)"]["appended"][0]
    assert [(row["season"], row["episode"]) for row in (first, second)] == [(2, 4), (2, 5)]
    assert (first["tvdb"], first["tmdb"]) == (9564553, 4271770)
    assert (second["tvdb"], second["tmdb"]) == (9644229, 4271771)
    assert "33" not in json.dumps(layout.entries)
    assert "34" not in json.dumps(layout.entries)


def test_an_s0_tvdb_edge_yields_no_tvdb_id_rather_than_a_guessed_one() -> None:
    """The decoy pair above must not borrow the Final Chapters' ids."""
    show = replace(
        finale_two_halves_show(),
        specials=(
            *finale_two_halves_show().specials,
            tmdb_structure.Episode(
                season=0,
                number=38,
                air=date(2021, 1, 15),
                title="A recap special",
                plot="Previously on.",
                runtime=24,
                tmdb=4271772,
            ),
        ),
    )
    table = snapshot(
        {
            "mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}},
            "mal:2": {"tmdb_show:100:s2": {"1-3": "1-3"}},
            "mal:49627": {
                "tmdb_show:100:s0": {"1": "38"},
                "tvdb_show:900:s0": {"1": "36"},
            },
        }
    )
    measured = tvdb_specials.Table(
        rows={(900, 4, 29): 9564553, (900, 4, 30): 9644229},
        source="test",
        measured="2026-12-09",
    )
    layout = anime_layout.derive(
        (
            release("Titan (2020)", 1, 4),
            release("Titan 2 (2021)", 2, 3, first=date(2021, 1, 1), last=date(2021, 1, 15)),
            release(
                "Titan Extras (2021)",
                49627,
                1,
                first=date(2021, 1, 15),
                kind="TV Special",
                relations=(("Prequel", 2),),
            ),
        ),
        table,
        FakeStructure({100: show}),
        tvdb=measured,
    )
    appended = {entry["folder"]: entry for entry in layout.entries}["Titan Extras (2021)"][
        "appended"
    ][0]
    assert "tvdb" not in appended
    assert appended["tmdb"] == 4271772


def test_a_measured_tvdb_row_names_an_appended_episode_by_its_own_id() -> None:
    structure = FakeStructure({100: finale_show()})
    table = snapshot(
        {
            "mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}},
            "mal:2": {"tmdb_show:100:s2": {"1-3": "1-3"}},
            "mal:3": {
                "tmdb_show:100:s0": {"1": "36"},
                "tvdb_show:900:s2": {"1": "4"},
            },
        }
    )
    measured = tvdb_specials.Table(
        rows={(900, 2, 4): 9564553}, source="test", measured="2026-12-09"
    )
    layout = anime_layout.derive(
        (
            release("Titan (2020)", 1, 4),
            release("Titan 2 (2021)", 2, 3, first=date(2021, 1, 1), last=date(2021, 1, 15)),
            release(
                "Titan Final Chapters (2021)",
                3,
                1,
                first=date(2021, 1, 15),
                kind="TV Special",
                relations=(("Prequel", 2),),
            ),
        ),
        table,
        structure,
        tvdb=measured,
    )
    special = {entry["folder"]: entry for entry in layout.entries}["Titan Final Chapters (2021)"]
    assert special["appended"][0]["tvdb"] == 9564553
    assert special["appended"][0]["tmdb"] == 4271770


def test_a_chain_special_with_no_tmdb_prose_is_refused() -> None:
    show = replace(finale_show(), specials=())
    table = snapshot(
        {
            "mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}},
            "mal:2": {"tmdb_show:100:s2": {"1-3": "1-3"}},
            "mal:3": {"tmdb_show:100:s0": {"1": "36"}},
        }
    )
    layout = anime_layout.derive(
        (
            release("Titan (2020)", 1, 4),
            release("Titan 2 (2021)", 2, 3, first=date(2021, 1, 1), last=date(2021, 1, 15)),
            release(
                "Titan Final Chapters (2021)",
                3,
                1,
                first=date(2021, 1, 15),
                kind="TV Special",
                relations=(("Prequel", 2),),
            ),
        ),
        table,
        FakeStructure({100: show}),
    )
    row = rows_by_folder(layout)["Titan Final Chapters (2021)"]
    assert row.status == "refused"
    assert "lists no S00E36" in row.detail


def test_one_tile_carries_the_show_s_seasons_and_the_fold_it_needs() -> None:
    structure = FakeStructure({100: titan_show()})
    table = snapshot(
        {
            "mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}},
            "mal:2": {"tmdb_show:100:s2": {"1-3": "1-3"}},
        }
    )
    layout = anime_layout.derive(
        (
            release("Titan (2020)", 1, 4),
            release("Titan 2 (2021)", 2, 3, first=date(2021, 1, 1), last=date(2021, 1, 15)),
        ),
        table,
        structure,
    )
    assert [tile.show.id for tile in layout.tiles] == [100]
    entries = {entry["folder"]: entry for entry in layout.entries}
    assert entries["Titan (2020)"]["seasons"] == [[1, 4], [2, 3]]
    assert "merge_into" not in entries["Titan (2020)"]
    assert entries["Titan 2 (2021)"]["merge_into"] == "Titan (2020)"
    assert entries["Titan 2 (2021)"]["base"] == 4
    assert entries["Titan 2 (2021)"]["position"] == 2
    assert entries["Titan 2 (2021)"]["evidence"] == "snapshot"


def test_the_snapshot_offset_decides_not_the_air_date_fit() -> None:
    """A one-week gap between releases: a fitted window would start a cour early."""
    structure = FakeStructure({100: titan_show()})
    table = snapshot(
        {
            "mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}},
            "mal:2": {"tmdb_show:100:s2": {"1-3": "1-3"}},
        }
    )
    layout = anime_layout.derive(
        (
            release("Titan (2020)", 1, 4),
            # MAL says this one started on S01E05's date; the snapshot says S02E01.
            release("Titan 2 (2021)", 2, 3, first=date(2020, 1, 29), last=date(2021, 1, 15)),
        ),
        table,
        structure,
    )
    rows = rows_by_folder(layout)
    assert rows["Titan 2 (2021)"].status == "refused"
    assert "2021-01-01" in rows["Titan 2 (2021)"].detail
    assert "needs this folder" in rows["Titan 2 (2021)"].detail


def test_a_snapshot_edge_in_the_wrong_season_is_placed_by_the_shared_tvdb_show() -> None:
    """The ``Fairy Tail: Final Series`` shape: right width, wrong TMDB season."""
    structure = FakeStructure({100: titan_show()})
    table = snapshot(
        {
            "mal:1": {
                "tmdb_show:100:s1": {"1-4": "1-4"},
                "tvdb_show:900:s1": {"1-4": "1-4"},
            },
            "mal:2": {
                "tmdb_show:100:s1": {"1-3": "1-3"},
                "tvdb_show:900:s2": {"1-3": "1-3"},
            },
        }
    )
    layout = anime_layout.derive(
        (
            release("Titan (2020)", 1, 4),
            release("Titan 2 (2021)", 2, 3, first=date(2021, 1, 1), last=date(2021, 1, 15)),
        ),
        table,
        structure,
    )
    entries = {entry["folder"]: entry for entry in layout.entries}
    assert entries["Titan 2 (2021)"]["base"] == 4
    assert entries["Titan 2 (2021)"]["evidence"] == "ordinal"
    assert entries["Titan 2 (2021)"]["merge_into"] == "Titan (2020)"


def test_a_failing_edge_that_a_tile_needs_is_a_refusal() -> None:
    structure = FakeStructure({100: titan_show()})
    table = snapshot(
        {
            "mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}},
            "mal:2": {"tmdb_show:100:s1": {"1-4": "1-4"}},
        }
    )
    layout = anime_layout.derive(
        (
            release("Titan (2020)", 1, 4),
            release("Titan Extra (2021)", 2, 5, first=date(2021, 1, 1), last=date(2021, 1, 29)),
        ),
        table,
        structure,
    )
    rows = rows_by_folder(layout)
    assert rows["Titan Extra (2021)"].status == "refused"
    assert "TMDB 100 needs this folder" in rows["Titan Extra (2021)"].detail
    assert [tile.show.id for tile in layout.tiles] == []


def test_two_folders_claiming_one_window_are_both_refused() -> None:
    structure = FakeStructure({100: titan_show()})
    table = snapshot(
        {
            "mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}},
            "mal:2": {"tmdb_show:100:s1": {"1-4": "1-4"}},
        }
    )
    layout = anime_layout.derive(
        (release("Titan (2020)", 1, 4), release("Titan Copy (2020)", 2, 4)),
        table,
        structure,
    )
    assert layout.tiles == ()
    refused = {row.folder for row in layout.refusals}
    assert refused == {"Titan (2020)", "Titan Copy (2020)"}
    assert all("claim the same episodes" in row.detail for row in layout.refusals)


def test_a_flattened_second_cour_continues_after_the_placed_releases() -> None:
    """The ``Vigilantes`` shape: the snapshot says S02, TMDB keeps one season of 26."""
    structure = FakeStructure({200: flat_show(26)})
    table = snapshot(
        {
            "mal:1": {"tmdb_show:200:s1": {"1-13": "1-13"}},
            "mal:2": {"tmdb_show:200:s2": {"1-13": "1-13"}},
        }
    )
    layout = anime_layout.derive(
        (
            release("Vigilante (2025)", 1, 13, first=date(2025, 4, 7), last=date(2025, 6, 30)),
            release(
                "Vigilante 2 (2026)",
                2,
                13,
                first=date(2025, 4, 7) + timedelta(days=13 * 7),
                last=date(2025, 4, 7) + timedelta(days=25 * 7),
            ),
        ),
        table,
        structure,
    )
    entries = {entry["folder"]: entry for entry in layout.entries}
    assert entries["Vigilante 2 (2026)"]["base"] == 13
    assert entries["Vigilante 2 (2026)"]["evidence"] == "continuation"
    assert entries["Vigilante 2 (2026)"]["merge_into"] == "Vigilante (2025)"


def test_a_continuation_needs_the_first_air_date_to_agree() -> None:
    structure = FakeStructure({200: flat_show(26)})
    table = snapshot(
        {
            "mal:1": {"tmdb_show:200:s1": {"1-13": "1-13"}},
            "mal:2": {"tmdb_show:200:s2": {"1-13": "1-13"}},
        }
    )
    start = date(2025, 4, 7)
    layout = anime_layout.derive(
        (
            release("Vigilante (2025)", 1, 13, first=start, last=start + timedelta(days=12 * 7)),
            release(
                "Vigilante 2 (2027)",
                2,
                13,
                first=start + timedelta(days=365),
                last=start + timedelta(days=(365 + 12 * 7)),
            ),
        ),
        table,
        structure,
    )
    rows = rows_by_folder(layout)
    assert rows["Vigilante 2 (2027)"].status == "refused"
    assert "2025-07-07" in rows["Vigilante 2 (2027)"].detail


def test_a_single_release_keeps_its_own_tile_and_writes_no_record() -> None:
    structure = FakeStructure({100: titan_show()})
    table = snapshot({"mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}}})
    layout = anime_layout.derive((release("Titan (2020)", 1, 4),), table, structure)
    assert layout.tiles == ()
    assert layout.entries == ()
    assert [row.status for row in layout.rows] == ["single"]


def test_a_folder_with_no_snapshot_entry_is_a_note() -> None:
    structure = FakeStructure({100: titan_show()})
    layout = anime_layout.derive(
        (release("Titan (2020)", 1, 4),), snapshot({}), structure
    )
    assert layout.entries == ()
    assert layout.rows[0].status == "note"
    assert "does not list MAL 1" in layout.rows[0].detail


def test_a_film_is_never_a_window_in_a_season_list() -> None:
    structure = FakeStructure({100: titan_show()})
    table = snapshot({"mal:1": {"tmdb_movie:300": {}}})
    layout = anime_layout.derive(
        (release("Titan Movie", 1, 1, kind="Movie", first=date(2022, 1, 1)),), table, structure
    )
    assert layout.entries == ()
    assert layout.rows[0].status == "single"
    assert "TMDB film 300" in layout.rows[0].detail


def test_a_film_is_recorded_with_the_tmdb_id_that_pins_it() -> None:
    """A film earns no entry, so the plan would read it as a one-episode series.

    The document therefore names it under ``films``, and the plugin lays it out as
    a movie (``docs/anime-mixed-library.md``).
    """
    structure = FakeStructure({100: titan_show()})
    table = snapshot({"mal:1": {"tmdb_movie:300": {}}})
    layout = anime_layout.derive(
        (release("Titan Movie", 1, 1, kind="Movie", first=date(2022, 1, 1)),), table, structure
    )

    assert layout.films == (films.FilmRecord(folder="Titan Movie", tmdb=300),)
    document = anime_layout.document(layout, generated=date(2026, 12, 10))
    assert document["films"] == [{"folder": "Titan Movie", "tmdb": 300}]
    assert films.parse(json.loads(json.dumps(document)))["titan movie"].tmdb == 300


def test_a_folder_the_snapshot_files_in_a_season_is_not_a_film() -> None:
    """One file is not the rule on its own: the identity has to name a film too."""
    structure = FakeStructure({100: titan_show()})
    table = snapshot({"mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}}})
    layout = anime_layout.derive(
        (release("Titan (2020)", 1, 4, kind="Movie"),), table, structure
    )

    assert layout.films == ()


def test_two_tmdb_films_are_not_one_item() -> None:
    table = snapshot({"mal:1": {"tmdb_movie:300": {}, "tmdb_movie:301": {}}})
    layout = anime_layout.derive(
        (release("Titan Films", 1, 1, kind="Movie"),), table, FakeStructure({})
    )

    assert layout.films == ()


def test_an_episode_run_is_never_flattened_into_one_film() -> None:
    """A folder of 12 episodes stays a season even if a film edge names it."""
    table = snapshot({"mal:1": {"tmdb_movie:300": {}}})
    layout = anime_layout.derive(
        (release("Titan Compendium", 1, 12, kind="Movie"),), table, FakeStructure({})
    )

    assert layout.films == ()


def test_an_airing_folder_has_no_window_yet() -> None:
    structure = FakeStructure({100: titan_show()})
    table = snapshot({"mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}}})
    airing = anime_layout.Release(
        "Titan (2020)", facts(1, "Titan", episodes=None), 4, (1, 2, 3, 4)
    )
    layout = anime_layout.derive((airing,), table, structure)
    assert layout.entries == ()
    assert layout.rows[0].status == "single"


def test_a_folder_name_unlike_any_title_is_flagged_as_suspect() -> None:
    structure = FakeStructure({100: titan_show()})
    table = snapshot({"mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}}})
    release_row = anime_layout.Release(
        "Totally Unrelated (2020)", facts(1, "Titan"), 4, (1, 2, 3, 4)
    )
    layout = anime_layout.derive((release_row,), table, structure)
    assert "suspect:" in layout.rows[0].detail


def test_the_snapshot_digest_is_recorded_with_the_layout() -> None:
    structure = FakeStructure({100: titan_show()})
    table = snapshot({"mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}}}, digest="abc123")
    layout = anime_layout.derive(
        (release("Titan (2020)", 1, 4),), table, structure
    )
    document = anime_layout.document(layout, generated=date(2026, 12, 9))
    assert document["anibridge"] == {
        "sha256": "abc123",
        "schema": "3.0.3",
        "generated": "2026-11-22",
        "source": "snapshot",
    }


def test_the_second_run_writes_nothing(tmp_path: Path) -> None:
    structure = FakeStructure({100: titan_show()})
    table = snapshot(
        {
            "mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}},
            "mal:2": {"tmdb_show:100:s2": {"1-3": "1-3"}},
        }
    )
    releases = (
        release("Titan (2020)", 1, 4),
        release("Titan 2 (2021)", 2, 3, first=date(2021, 1, 1), last=date(2021, 1, 15)),
    )
    layout = anime_layout.derive(releases, table, structure)
    data = anime_layout.render_document(layout, generated=date(2026, 12, 9))
    spot = tmp_path / "anime_derived.json"
    assert anime_layout.write(spot, data) is True
    assert anime_layout.write(spot, data) is False
    again = anime_layout.render_document(
        anime_layout.derive(releases, table, structure), generated=date(2026, 12, 9)
    )
    assert again == data


def test_the_written_document_is_what_plan_and_sync_read() -> None:
    structure = FakeStructure({100: titan_show()})
    table = snapshot(
        {
            "mal:1": {"tmdb_show:100:s1": {"1-4": "1-4"}},
            "mal:2": {"tmdb_show:100:s2": {"1-3": "1-3"}},
        }
    )
    layout = anime_layout.derive(
        (
            release("Titan (2020)", 1, 4),
            release("Titan 2 (2021)", 2, 3, first=date(2021, 1, 1), last=date(2021, 1, 15)),
        ),
        table,
        structure,
    )
    document = anime_layout.document(layout, generated=date(2026, 12, 9))
    records = derived.parse(json.loads(json.dumps(document)))
    assert records["Titan 2 (2021)"].base == 4
    assert records["Titan 2 (2021)"].merge_into == "Titan (2020)"
    assert records["Titan 2 (2021)"].place(0) == (2, 1)
    assert records["Titan (2020)"].pinned_tmdb is None


def test_scores_are_deterministic_and_a_season_marker_does_not_change_the_title() -> None:
    assert title_match.normalise("Haikyū!! 2nd Season") == "haikyu"
    assert title_match.normalise("Haikyu!! 2nd Season") == title_match.normalise("Haikyu!!")
    assert title_match.title_score("Haikyu!!", "Haikyuu!!") == title_match.title_score(
        "Haikyu!!", "Haikyuu!!"
    )


def write_videos(folder: Path, names: tuple[str, ...]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_bytes(b"")
    return folder


def test_hydrate_reads_the_id_the_downloader_states(tmp_path: Path) -> None:
    root = write_videos(tmp_path / "src" / "Titan (2020)", ("Titan (2020) - E01 1080p.mkv",))
    write_videos(root, ("Titan (2020) - E02 1080p.mkv",))
    library = tmp_path / "library.json"
    library.write_text(
        json.dumps(
            {
                "entries": {
                    "animeunity/Titan (2020)": {
                        "episodes": [
                            [1, 1, "https://animeunity.cv/anime/10-titan/555", [], None, True]
                        ]
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    class Pages:
        def read(self, url: str) -> tuple[int | None, int | None, dict[str, object]]:
            assert url == "https://animeunity.cv/anime/10-titan"
            return 7, None, {"mal_id": 7, "url": url}

    folders, refused = anime_identity.hydrate(tmp_path / "src", library, Pages())
    assert refused == []
    assert [(folder.name, folder.mal_id, folder.ordinary) for folder in folders] == [
        ("Titan (2020)", 7, 2)
    ]
    assert folders[0].labels == (1, 2)
    assert folders[0].source_id == "10-titan"


def test_a_page_with_no_mal_id_keeps_the_anilist_id_it_states(tmp_path: Path) -> None:
    """MAL files some titles as one entry and AniList as two; the page says so."""
    write_videos(
        tmp_path / "src" / "Titan Special 2 (2023)",
        ("Titan Special 2 (2023) - E01 1080p.mkv",),
    )
    library = tmp_path / "library.json"
    library.write_text(
        json.dumps(
            {
                "entries": {
                    "animeunity/Titan Special 2 (2023)": {
                        "episodes": [
                            [1, 1, "https://animeunity.cv/anime/4945-titan/81791", [], None, True]
                        ]
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    class Pages:
        def read(self, url: str) -> tuple[int | None, int | None, dict[str, object]]:
            return None, 162314, {"mal_id": None, "anilist_id": 162314, "url": url}

    folders, refused = anime_identity.hydrate(tmp_path / "src", library, Pages())
    assert refused == []
    assert [(folder.mal_id, folder.anilist_id, folder.identity) for folder in folders] == [
        (None, 162314, "anilist:162314")
    ]


def test_hydrate_refuses_a_folder_the_downloader_never_logged(tmp_path: Path) -> None:
    write_videos(tmp_path / "src" / "Orphan (2020)", ("Orphan (2020) - E01 1080p.mkv",))
    library = tmp_path / "library.json"
    library.write_text(json.dumps({"entries": {}}), encoding="utf-8")

    folders, refused = anime_identity.hydrate(tmp_path / "src", library, object())  # type: ignore[arg-type]
    assert folders == []
    assert refused[0].mal_id is None
    assert "no entry for" in (refused[0].reason or "")


def test_hydrate_refuses_a_page_that_states_no_mal_id(tmp_path: Path) -> None:
    write_videos(tmp_path / "src" / "Titan (2020)", ("Titan (2020) - E01 1080p.mkv",))
    library = tmp_path / "library.json"
    library.write_text(
        json.dumps(
            {
                "entries": {
                    "animeunity/Titan (2020)": {
                        "episodes": [[1, 1, "https://animeunity.cv/anime/10-titan/555"]]
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    class Pages:
        def read(self, url: str) -> tuple[int, dict[str, object]]:
            raise anime_identity.IdentityError("the anime page's payload carries no mal_id")

    folders, refused = anime_identity.hydrate(tmp_path / "src", library, Pages())
    assert folders == []
    assert "carries no mal_id" in (refused[0].reason or "")


def test_an_empty_folder_is_arriving_not_refused(tmp_path: Path) -> None:
    (tmp_path / "src" / "Titan (2020)").mkdir(parents=True)
    library = tmp_path / "library.json"
    library.write_text(json.dumps({"entries": {}}), encoding="utf-8")
    folders, refused = anime_identity.hydrate(tmp_path / "src", library, object())  # type: ignore[arg-type]
    assert refused == []
    assert folders[0].arriving


def test_two_library_entries_for_one_folder_are_ambiguous(tmp_path: Path) -> None:
    folder = "Titan (2020)"
    entries = {
        "animeunity/Titan (2020)": {"episodes": []},
        "other/Titan (2020)": {"episodes": []},
    }
    with pytest.raises(anime_identity.IdentityError, match="2 library.json entries"):
        anime_identity.entry(entries, folder)

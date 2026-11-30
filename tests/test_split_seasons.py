"""Multi-season anime published as one numbered entry per season.

AnimeUnity has no seasons inside an entry - ``My Hero Academia 2`` is an entry of
its own, numbering from 1 - while the metadata provider has one show with N
seasons. Measured on the whole archive on 2026-11-30 (6 290 entries): 534 titles
are ``<Title> <n>`` with a ``<Title>`` entry beside them, forming 374 families;
367 of those publish a ``2``, and the other 7 are the reason that clause exists
(``Macross 7``, ``Black Jack 21``). The 126 numbered titles with no base entry at
all are ``Part 2``/``Season 2`` spellings or names that end in digits
(``Eyeshield 21``, ``Golgo 13``, ``Kaiju No. 8``), and a one-video numbered folder
is a film (``Gintama 2``).
"""

from __future__ import annotations

from mediaforge.naming import split_seasons


def _refs(*folders: tuple[str, int]) -> dict[str, split_seasons.SeasonRef]:
    return split_seasons.resolve(folders)


def test_a_numbered_sibling_is_a_season_of_the_folder_it_names() -> None:
    refs = _refs(
        ("My Hero Academia (2016)", 13),
        ("My Hero Academia 2 (2017)", 25),
        ("My Hero Academia 3 (2018)", 25),
    )

    assert refs["My Hero Academia 2 (2017)"] == split_seasons.SeasonRef(
        "My Hero Academia (2016)", 2
    )
    assert refs["My Hero Academia 3 (2018)"].season == 3
    assert refs["My Hero Academia (2016)"].season == 1


def test_a_lone_later_number_is_a_series_not_a_season() -> None:
    refs = _refs(("Macross (1982)", 36), ("Macross 7 (1994)", 49))

    assert refs == {}


def test_a_gap_after_a_proven_season_two_still_belongs_to_the_family() -> None:
    refs = _refs(("Foo (2016)", 12), ("Foo 2 (2017)", 12), ("Foo 4 (2019)", 12))

    assert refs["Foo 4 (2019)"].season == 4
    assert "Foo 3 (2018)" not in refs


def test_a_number_without_its_base_sibling_names_nothing() -> None:
    refs = _refs(("Mob Psycho 100 (2016)", 12), ("My Hero Academia 2 (2017)", 25))

    assert refs == {}


def test_a_single_video_numbered_folder_is_a_film_not_a_season() -> None:
    refs = _refs(("Gintama (2006)", 367), ("Gintama 2 (2017)", 1))

    assert refs == {}


def test_a_base_that_two_folders_share_is_ambiguous() -> None:
    refs = _refs(
        ("The Flash (2014)", 184),
        ("The Flash (2023)", 1),
        ("The Flash 2 (2015)", 23),
    )

    assert refs == {}


def test_a_season_may_not_premiere_before_its_base() -> None:
    refs = _refs(("Foo (2020)", 12), ("Foo 2 (2019)", 12))

    assert refs == {}


def test_two_folders_cannot_claim_the_same_season() -> None:
    refs = _refs(
        ("Foo (2016)", 12),
        ("Foo 2 (2017)", 12),
        ("Foo 2 (2018)", 12),
        ("Foo 3 (2019)", 12),
    )

    assert "Foo 2 (2017)" not in refs
    assert "Foo 2 (2018)" not in refs
    assert refs["Foo 3 (2019)"].season == 3


def test_a_number_past_the_catalogue_seasons_stays_a_name() -> None:
    refs = _refs(("Mob Psycho (2016)", 12), ("Mob Psycho 100 (2019)", 13))

    assert refs == {}


def test_a_case_and_spacing_difference_still_finds_the_base() -> None:
    refs = _refs(("my  hero academy (2016)", 13), ("My Hero Academy 2 (2017)", 25))

    assert refs["My Hero Academy 2 (2017)"].anchor == "my  hero academy (2016)"

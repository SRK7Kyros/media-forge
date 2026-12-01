"""Season overviews: the true episode range per season, from the snapshot counts.

TMDB's prose overviews contradict its own episode counts (One Piece S3 prose
says 78-92 for 14 episodes; S3 and S4 both claim episode 92), so the
``season.nfo`` overview states the range derived from the counts, never the
prose.
"""

from __future__ import annotations

from pathlib import PurePath

import pytest

from mediaforge import nfo
from mediaforge.linker import Linker
from mediaforge.liveness import FOLDER_NFOS as LIVENESS_FOLDER_NFOS
from mediaforge.models import NfoSpec
from mediaforge.naming import episode_layout, season_spec, seasons
from mediaforge.planner import FOLDER_NFOS as PLANNER_FOLDER_NFOS
from mediaforge.verify import FOLDER_NFOS as VERIFY_FOLDER_NFOS
from mediaforge.verify import Verifier

from .conftest import Fixture, requires_symlinks
from .test_seasons import _show

pytestmark = requires_symlinks

RANGES = {
    1: (1, 61, 61),
    2: (62, 77, 16),
    3: (78, 91, 14),
    4: (92, 130, 39),
    5: (131, 143, 13),
    6: (144, 195, 52),
    7: (196, 228, 33),
    8: (229, 263, 35),
    9: (264, 336, 73),
    10: (337, 381, 45),
    11: (382, 407, 26),
    12: (408, 421, 14),
    13: (422, 522, 101),
    14: (523, 580, 58),
    15: (581, 642, 62),
    16: (643, 692, 50),
    17: (693, 748, 56),
    18: (749, 803, 55),
    19: (804, 877, 74),
    20: (878, 891, 14),
    21: (892, 1088, 197),
    22: (1089, 1155, 67),
    23: (1156, 1180, 25),
}


def test_shipped_ranges_cover_1_to_1180_without_gaps() -> None:
    show = _show()
    assert {span.season for span in show.seasons} == set(RANGES)
    for season, expected in RANGES.items():
        assert show.season_range(season) == expected


def test_shipped_ranges_disagree_with_tmdb_prose_where_expected() -> None:
    """The four seasons whose prose overview contradicts the counts."""
    show = _show()
    assert show.season_range(3) == (78, 91, 14)  # prose says 78-92
    assert show.season_range(13) == (422, 522, 101)  # prose says 422-516
    assert show.season_range(14) == (523, 580, 58)  # prose says 517-578
    assert show.season_range(15) == (581, 642, 62)  # prose says 579-628


@pytest.mark.parametrize(
    ("season", "expected"),
    [
        (1, "Saga del Mare Orientale. Episodi dal 1 al 61 (61 episodi)."),
        (3, "Saga dell'isola invernale. Episodi dal 78 al 91 (14 episodi)."),
        (6, "Saga dell'Isola nel Cielo. Episodi dal 144 al 195 (52 episodi)."),
        (
            13,
            "Saga di Impel Down e Marineford. Episodi dal 422 al 522 (101 episodi).",
        ),
        (
            14,
            "Saga dell'isola degli uomini-pesce. Episodi dal 523 al 580 (58 episodi).",
        ),
        (15, "Saga di Punk Hazard. Episodi dal 581 al 642 (62 episodi)."),
        (23, "Stagione 23. Episodi dal 1156 al 1180 (25 episodi)."),
    ],
)
def test_overview_states_the_true_range(season: int, expected: str) -> None:
    assert seasons.season_overview(_show(), season) == expected


def test_overview_of_an_unmapped_season_is_none() -> None:
    assert seasons.season_overview(_show(), 24) is None


def test_single_episode_season_uses_the_singular() -> None:
    entry = seasons.parse(
        {"shows": [{"title": "Solo", "mode": "absolute", "seasons": [[1, 1, "Pilot"]]}]}
    )[0]
    assert seasons.season_overview(entry, 1) == "Pilot. Episodi dal 1 al 1 (1 episodio)."


def test_a_map_without_titles_still_parses_and_falls_back() -> None:
    entries = seasons.parse(
        {"shows": [{"title": "X", "mode": "absolute", "seasons": [[1, 61], [2, 16]]}]}
    )
    entry = entries[0]
    assert entry.season_title(1) is None
    assert seasons.season_overview(entry, 2) == "Stagione 2. Episodi dal 62 al 77 (16 episodi)."


def test_a_blank_title_falls_back() -> None:
    assert seasons.overview_text(4, "   ", 92, 130, 39) == (
        "Stagione 4. Episodi dal 92 al 130 (39 episodi)."
    )


@pytest.mark.parametrize(
    "document",
    [
        {"shows": [{"title": "X", "mode": "absolute", "seasons": [[1, 12, 3]]}]},
        {"shows": [{"title": "X", "mode": "absolute", "seasons": [[1, 12, "a", "b"]]}]},
        {"shows": [{"title": "X", "mode": "absolute", "seasons": [["1", 12, "a"]]}]},
    ],
)
def test_a_bad_third_element_is_refused(document: object) -> None:
    with pytest.raises(seasons.SeasonMapError):
        seasons.parse(document)


def test_observed_range_spans_the_files_on_disk() -> None:
    assert seasons.observed_overview(1, [1, 3]) == (
        "Stagione 1. Episodi dal 1 al 3 (2 episodi)."
    )
    assert seasons.observed_overview(2, []) is None


def test_episode_layout_emits_season_nfo_beside_the_episode_nfo() -> None:
    spec = season_spec(3, "Saga dell'isola invernale. Episodi dal 78 al 91 (14 episodi).")
    layout = episode_layout(
        "anime", "One Piece (1999)", 3, 78, ".mp4", None, season_nfo=spec,
        emit_episode_nfo=True,
    )
    assert layout.nfos[1][0] == PurePath(
        "One Piece (1999)", "Season 03", "season.nfo"
    )
    assert layout.nfos[1][1] == spec


def test_season_nfo_renders_with_season_root() -> None:
    spec = NfoSpec(
        kind="season",
        elements=(("seasonnumber", "3"), ("overview", "Saga. Episodi dal 78 al 91.")),
    )
    assert nfo.render(spec) == (
        b'<?xml version="1.0" encoding="utf-8"?>\n'
        b"<season>\n"
        b"  <seasonnumber>3</seasonnumber>\n"
        b"  <overview>Saga. Episodi dal 78 al 91.</overview>\n"
        b"</season>\n"
    )


def test_season_spec_carries_plot_for_jellyfin() -> None:
    """Jellyfin's NFO parser reads ``plot``, not ``overview``."""
    spec = season_spec(3, "Saga. Episodi dal 78 al 91 (14 episodi).")
    assert ("plot", "Saga. Episodi dal 78 al 91 (14 episodi).") in spec.elements
    assert ("overview", "Saga. Episodi dal 78 al 91 (14 episodi).") in spec.elements
    rendered = nfo.render(spec).decode("utf-8")
    assert "<plot>Saga. Episodi dal 78 al 91 (14 episodi).</plot>" in rendered


def test_season_spec_escapes_xml() -> None:
    spec = season_spec(1, "A < B & C. Episodi dal 1 al 1 (1 episodio).")
    rendered = nfo.render(spec).decode("utf-8")
    assert "A &lt; B &amp; C" in rendered


def test_season_nfo_is_a_first_class_folder_nfo() -> None:
    assert "season.nfo" in PLANNER_FOLDER_NFOS
    assert "season.nfo" in LIVENESS_FOLDER_NFOS
    assert "season.nfo" in VERIFY_FOLDER_NFOS


def test_first_sync_writes_season_nfo_and_verify_stays_clean(
    pipeline, library: Fixture
) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    season_nfo = (
        library.clone / "Anime" / "One Piece (1999)" / "Season 17" / "season.nfo"
    )
    assert season_nfo.is_file()
    assert (
        season_nfo.read_text(encoding="utf-8")
        == "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n"
        "<season>\n"
        "  <seasonnumber>17</seasonnumber>\n"
        "  <plot>Saga Di Dressrosa (2). Episodi dal 693 al 748 (56 episodi).</plot>\n"
        "  <overview>Saga Di Dressrosa (2). Episodi dal 693 al 748 (56 episodi).</overview>\n"
        "</season>\n"
    )
    report = Verifier(library.settings, store, Linker()).run()
    assert report.ok, report.orphan_files
    assert not any("season.nfo" in path for path in report.orphan_files)


def test_deleting_a_mapped_title_prunes_its_season_nfos(
    pipeline, library: Fixture
) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    season_dir = library.clone / "Anime" / "One Piece (1999)" / "Season 17"
    assert (season_dir / "season.nfo").is_file()

    source_dir = library.source("anime") / "One Piece (ITA) (1999)"
    for path in source_dir.iterdir():
        path.unlink()
    source_dir.rmdir()

    pipe.sync(trigger="prune")
    assert not season_dir.exists()
    assert not (season_dir / "season.nfo").exists()

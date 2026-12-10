"""Episode names derived from TMDB runtimes and the provider's own labels.

The case that motivated the rule (2026-12-10, Detective Conan): TMDB states
episode 11 as a 50-minute special, the downloader served it as two 25-minute
videos at labels 11 and 12, and every name after label 12 was one episode ahead
of the file it sat on.  The rule is pure arithmetic over data both sides already
have, and a title whose data does not close is refused whole.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from mediaforge.episode_titles import (
    Alignment,
    EpisodeTitleService,
    Refusal,
    align,
    cache_spot,
    part_name,
    plain_name,
)
from mediaforge.linker import Linker
from mediaforge.pipeline import Pipeline
from mediaforge.plugin_loader import load_plugins
from mediaforge.state import SqliteStateStore
from mediaforge.tmdb_structure import Episode

from .conftest import PLUGIN_DIR, make_env, requires_symlinks, write


def _episode(number: int, runtime: int | None, name: str | None) -> Episode:
    return Episode(season=1, number=number, air=None, title=name, runtime=runtime)


def _spans(*ranges: tuple[int, int]) -> list[tuple[int, int]]:
    return list(ranges)


def _labels(result: Alignment) -> dict[int, str]:
    return {label: result.title_for(label, label) for label in sorted(result.labels)}


def test_a_fifty_minute_episode_in_two_files_names_the_second_half() -> None:
    """The motivating case: TMDB E2 is 50 minutes, labels 2 and 3 hold its halves."""
    episodes = [
        _episode(1, 25, "Il calciatore ricattato"),
        _episode(2, 50, "Il caso della sonata al chiaro di luna (1/2)"),
        _episode(3, 25, "Una bambina da salvare"),
    ]
    result = align(episodes, _spans((1, 1), (2, 2), (3, 3), (4, 4)))

    assert isinstance(result, Alignment)
    assert _labels(result) == {
        1: "Il calciatore ricattato",
        2: "Il caso della sonata al chiaro di luna (1/2)",
        3: "Il caso della sonata al chiaro di luna (2/2)",
        4: "Una bambina da salvare",
    }
    assert result.demoted == ()


def test_a_file_holding_every_half_of_a_split_episode_keeps_the_plain_title() -> None:
    """The provider merged both labels into one file, so the marker is false."""
    episodes = [
        _episode(1, 25, "Primo"),
        _episode(2, 50, "Lo special (1/2)"),
        _episode(3, 25, "Terzo"),
        _episode(4, 25, "Quarto"),
        _episode(5, 25, "Quinto"),
    ]
    result = align(episodes, _spans((1, 1), (2, 3), (4, 4), (5, 5), (6, 6)))

    assert isinstance(result, Alignment)
    assert result.title_for(2, 3) == "Lo special"
    assert result.title_for(2, 2) == "Lo special (1/2)"


def test_a_doubled_episode_without_a_marker_names_both_halves() -> None:
    """No marker on TMDB's side: both files are halves, so both say which."""
    assert part_name("Lo special", 1, 2) == "Lo special (1/2)"
    assert part_name("Lo special", 2, 2) == "Lo special (2/2)"


def test_a_four_part_marker_continues_from_the_third() -> None:
    """TMDB states ``(3/4)`` on its own entry; the fourth half is arithmetic."""
    assert part_name("Il caso (3/4)", 1, 2) == "Il caso (3/4)"
    assert part_name("Il caso (3/4)", 2, 2) == "Il caso (4/4)"


def test_a_run_marker_is_advanced_one_label_at_a_time() -> None:
    assert part_name("La saga (1-4)", 3, 4) == "La saga (3)"


def test_a_plain_name_loses_only_a_trailing_marker() -> None:
    assert plain_name("Il caso (1/2)") == "Il caso"
    assert plain_name("Il caso (1996)") == "Il caso (1996)"


def test_tmdb_placeholder_names_are_not_written_as_titles() -> None:
    assert part_name("Episodio 1225", 1, 1) == ""
    assert plain_name("Episode 1225") == ""


def test_a_run_that_does_not_close_at_the_provider_width_is_refused() -> None:
    """Four slots of runtime against a provider that numbers three labels."""
    episodes = [
        _episode(1, 25, "Primo"),
        _episode(2, 50, "Doppio (1/2)"),
        _episode(3, 25, "Terzo"),
    ]
    result = align(episodes, _spans((1, 1), (2, 2), (3, 3)))

    assert isinstance(result, Refusal)
    assert "close at 4 labels" in result.reason


def test_one_episode_without_a_runtime_refuses_the_title() -> None:
    episodes = [
        _episode(1, 25, "Primo"),
        _episode(2, None, "Ignoto"),
    ]
    result = align(episodes, _spans((1, 1), (2, 2)))

    assert isinstance(result, Refusal)
    assert "no runtime for 1 of 2" in result.reason


def test_a_second_half_the_provider_never_downloaded_costs_no_label() -> None:
    """The doubled episode whose second label is missing is demoted whole."""
    episodes = [
        _episode(1, 25, "Primo"),
        _episode(2, 50, "Doppio (1/2)"),
        _episode(3, 25, "Terzo"),
        _episode(4, 25, "Quarto"),
    ]
    result = align(episodes, _spans((1, 1), (2, 2), (4, 4)))

    assert isinstance(result, Alignment)
    assert result.demoted == (2,)
    assert result.width == 4
    assert result.title_for(1, 1) == "Primo"
    assert result.title_for(4, 4) == "Quarto"


def test_a_file_spanning_two_episodes_takes_the_first_ones_name() -> None:
    """``E1245-E1246`` holds two TMDB episodes; the item is the first one."""
    episodes = [
        _episode(1, 25, "Primo"),
        _episode(2, 25, "Secondo"),
        _episode(3, 25, "Terzo"),
    ]
    result = align(episodes, _spans((1, 1), (2, 3)))

    assert isinstance(result, Alignment)
    assert result.title_for(2, 3) == "Secondo"


class _Titles:
    """A resolver over fixed data, standing in for the cache-first TMDB reader."""

    def __init__(self, episodes: list[Episode], refusal: str | None = None) -> None:
        self._episodes = episodes
        self._refusal = refusal

    def alignment(self, title: str, year: int | None, spans):
        assert (title, year) == ("Detective Conan", 1996)
        if self._refusal is not None:
            return Refusal(self._refusal)
        return align(self._episodes, spans)


def _fixture(tmp_path: Path, titles: _Titles):
    anime = tmp_path / "anime"
    source = anime / "Detective Conan (1996)"
    for label in (1, 2, 3, 4):
        write(source / f"Detective Conan (1996) - E{label:04d} 1080p.mkv")
    clone = tmp_path / "clone"
    state = tmp_path / "state"
    repo = tmp_path / "repo"
    repo.mkdir()
    env = make_env(
        clone,
        state,
        {"animeunity": anime},
        MF_PLUGIN_OVERRIDE_ANIMEUNITY="streaming_community",
    )
    from mediaforge.config import load_settings

    settings = load_settings(repo, environ=env)
    store = SqliteStateStore(state / "mediaforge.db")
    pipe = Pipeline(
        settings,
        store,
        Linker(),
        dry_run=False,
        plugins=load_plugins(PLUGIN_DIR),
        titles=titles,
    )
    return pipe, store, clone


EPISODES = [
    _episode(1, 25, "Il calciatore ricattato"),
    _episode(2, 50, "Il caso della sonata al chiaro di luna (1/2)"),
    _episode(3, 25, "Una bambina da salvare"),
]


@requires_symlinks
def test_sync_writes_the_aligned_title_and_leaves_the_layout_alone(tmp_path: Path) -> None:
    pipe, store, clone = _fixture(tmp_path, _Titles(EPISODES))
    try:
        pipe.sync(trigger="test")
    finally:
        store.close()

    folder = clone / "Anime" / "Detective Conan (1996)" / "Season 01"
    assert sorted(path.name for path in folder.glob("*.mkv")) == [
        "Detective Conan (1996) - S01E01.mkv",
        "Detective Conan (1996) - S01E02.mkv",
        "Detective Conan (1996) - S01E03.mkv",
        "Detective Conan (1996) - S01E04.mkv",
    ]
    second = (folder / "Detective Conan (1996) - S01E02.nfo").read_text(encoding="utf-8")
    third = (folder / "Detective Conan (1996) - S01E03.nfo").read_text(encoding="utf-8")
    fourth = (folder / "Detective Conan (1996) - S01E04.nfo").read_text(encoding="utf-8")
    assert "<title>Il caso della sonata al chiaro di luna (1/2)</title>" in second
    assert "<title>Il caso della sonata al chiaro di luna (2/2)</title>" in third
    assert "<title>Una bambina da salvare</title>" in fourth
    assert "<episode>4</episode>" in fourth


@requires_symlinks
def test_removing_the_nfos_and_running_the_pass_again_restores_the_same_bytes(
    tmp_path: Path,
) -> None:
    """Regeneration: the names come from the data, not from the first run."""
    pipe, store, clone = _fixture(tmp_path, _Titles(EPISODES))
    try:
        pipe.sync(trigger="test")
    finally:
        store.close()
    folder = clone / "Anime" / "Detective Conan (1996)" / "Season 01"
    first = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(folder.glob("*.nfo"))
    }
    for path in folder.glob("*.nfo"):
        path.unlink()

    store = SqliteStateStore(tmp_path / "state" / "mediaforge.db")
    pipe = Pipeline(
        pipe.settings,
        store,
        Linker(),
        dry_run=False,
        plugins=load_plugins(PLUGIN_DIR),
        titles=_Titles(EPISODES),
    )
    try:
        pipe.sync(trigger="regeneration")
    finally:
        store.close()

    again = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(folder.glob("*.nfo"))
    }
    assert again == first


@requires_symlinks
def test_a_refused_title_keeps_its_episode_nfos_nameless(tmp_path: Path) -> None:
    pipe, store, clone = _fixture(tmp_path, _Titles(EPISODES, refusal="runtimes do not close"))
    try:
        pipe.sync(trigger="test")
    finally:
        store.close()

    folder = clone / "Anime" / "Detective Conan (1996)" / "Season 01"
    for path in folder.glob("*.nfo"):
        assert "<title>" not in path.read_text(encoding="utf-8")


def _prime(cache: Path, language: str, path: str, payload: object, params=None) -> None:
    spot = cache_spot(cache, language, path, params)
    spot.parent.mkdir(parents=True, exist_ok=True)
    spot.write_text(json.dumps(payload), encoding="utf-8")


def _prime_show(cache: Path, season: dict, language: str = "it-IT") -> None:
    _prime(
        cache,
        language,
        "/search/tv",
        {"results": [{"id": 7, "name": "Show", "first_air_date": "2020-01-01"}]},
        {"query": "Show"},
    )
    _prime(
        cache,
        language,
        "/tv/7",
        {"id": 7, "seasons": [{"season_number": 1, "episode_count": 2}]},
    )
    _prime(cache, language, "/tv/7/season/1", season)


def _two_episodes(first: str, second: str) -> dict:
    return {
        "episodes": [
            {"episode_number": 1, "name": first, "runtime": 25, "id": 11},
            {"episode_number": 2, "name": second, "runtime": 25, "id": 12},
        ]
    }


def test_a_placeholder_name_is_taken_from_the_language_that_has_one(
    tmp_path: Path,
) -> None:
    """``it-IT`` says ``Episodio 1``; the fallback names the item, the real one stays."""
    cache = tmp_path / "cache"
    _prime_show(cache, _two_episodes("Episodio 1", "Reale"))
    _prime_show(cache, _two_episodes("Real One", "Real Two"), language="en-US")
    service = EpisodeTitleService(tmp_path, cache=cache, offline=True, language="it-IT")

    result = service.alignment("Show", 2020, [(1, 1), (2, 2)])

    assert isinstance(result, Alignment)
    assert result.title_for(1, 1) == "Real One"
    assert result.title_for(2, 2) == "Reale"


def test_a_placeholder_stays_unnamed_when_the_fallback_is_not_cached(
    tmp_path: Path,
) -> None:
    """Offline without the fallback payload: the item is left unnamed, not refused."""
    cache = tmp_path / "cache"
    _prime_show(cache, _two_episodes("Episodio 1", "Reale"))
    service = EpisodeTitleService(tmp_path, cache=cache, offline=True, language="it-IT")

    result = service.alignment("Show", 2020, [(1, 1), (2, 2)])

    assert isinstance(result, Alignment)
    assert result.title_for(1, 1) == ""
    assert result.title_for(2, 2) == "Reale"

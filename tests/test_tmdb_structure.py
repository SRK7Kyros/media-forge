"""TMDB's reader: which search answer becomes a film, and what a cache miss means.

``--offline`` promised "never touch the network" while only Jikan honoured it; the
title resolution now reads ``/search/movie``, so the promise is enforced here: a
payload that is not in the cache is a named error, never a quiet fetch.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from mediaforge import tmdb_structure

ANSWER = {
    "results": [
        {
            "id": 1333100,
            "title": "Attack on Titan: THE LAST ATTACK",
            "original_title": "劇場版「進撃の巨人」完結編 THE LAST ATTACK",
            "release_date": "2024-03-20",
        },
        {"id": "not-an-id", "title": "ignored"},
        {"title": "no id at all"},
    ]
}


def source(cache: Path, *, offline: bool = False) -> tmdb_structure.Source:
    return tmdb_structure.Source(
        api_key="key", cache=cache, offline=offline, sleep=lambda _seconds: None
    )


def test_an_uncached_read_in_offline_mode_is_refused_not_fetched(tmp_path: Path) -> None:
    with pytest.raises(tmdb_structure.TmdbError) as raised:
        source(tmp_path, offline=True).films("Attack on Titan: The Last Attack", 2024)
    assert "not in the cache" in str(raised.value)
    assert "search/movie" in str(raised.value)


def test_a_search_is_cached_once_then_served_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, dict[str, str]]] = []

    def fake_get(  # noqa: ANN001 - tmdb_get's shape
        key: str, path: str, *, params: dict[str, str] | None = None, language: str = ""
    ) -> object:
        calls.append((path, dict(params or {})))
        return ANSWER

    monkeypatch.setattr(tmdb_structure, "tmdb_get", fake_get)
    first = source(tmp_path).films("Attack on Titan: The Last Attack", 2024)
    assert [(film.id, film.released) for film in first] == [(1333100, date(2024, 3, 20))]
    assert calls == [
        ("/search/movie", {"query": "Attack on Titan: The Last Attack", "year": "2024"})
    ]

    again = source(tmp_path, offline=True).films("Attack on Titan: The Last Attack", 2024)
    assert [film.id for film in again] == [1333100]
    assert len(calls) == 1


def test_a_search_answer_keeps_only_rows_with_an_id() -> None:
    films = tmdb_structure.parse_films(ANSWER)
    assert [film.id for film in films] == [1333100]
    assert films[0].original_title.startswith("劇場版")
    assert tmdb_structure.parse_films({}) == ()
    assert tmdb_structure.parse_films({"results": "no"}) == ()


def test_a_film_without_an_original_title_falls_back_to_its_title() -> None:
    films = tmdb_structure.parse_films({"results": [{"id": 7, "title": "Titan"}]})
    assert films[0].original_title == "Titan"
    assert films[0].released is None

"""The title ranker: TMDB candidates -> the snapshot's reverse edge -> MAL, or a refusal.

The chain is the one measured on 2026-12-09 for a folder whose page states no id
(``Attack on Titan - The Last Attack (2024)``): TMDB film 1333100, which the pinned
snapshot names as ``mal:59571``.  Nothing here searches MAL by title - the
self-hosted Jikan answers every ``/anime?q=`` with HTTP 500 - so the only id the
ranker may return is one the snapshot already states, and a ranker that cannot find
exactly one refuses.
"""

from __future__ import annotations

from datetime import date

import pytest

from mediaforge import anibridge, jikan, title_identity, tmdb_structure

LAST_ATTACK = "Attack on Titan: The Last Attack"
LAST_ATTACK_JA = "劇場版「進撃の巨人」完結編 THE LAST ATTACK"


def facts(
    mal_id: int,
    title: str,
    *,
    english: str | None = None,
    kind: str = "Movie",
) -> jikan.Facts:
    return jikan.Facts(
        mal_id=mal_id,
        title=title,
        title_english=english,
        type=kind,
        episodes=1,
        aired_from=date(2024, 11, 8),
        aired_to=None,
        relations=(),
    )


def film(
    film_id: int = 1333100,
    title: str = "Attack on Titan: THE LAST ATTACK",
    original: str = LAST_ATTACK_JA,
    released: date | None = date(2024, 3, 20),
) -> tmdb_structure.Film:
    return tmdb_structure.Film(film_id, title, original, released)


def snapshot(nodes: dict[str, tuple[int, ...]]) -> anibridge.Snapshot:
    document: dict[str, object] = {
        "$meta": {"schema_version": "3.0.3", "generated_on": "2026-11-22"}
    }
    for identity, films in nodes.items():
        document[identity] = {f"tmdb_movie:{movie}": None for movie in films}
    return anibridge.parse(document, sha256="test", source="test")


def films_of(*hits: tmdb_structure.Film):
    """A stand-in for ``Source.films``: every query answers the same candidates."""

    def read(_title: str, _year: int | None) -> tuple[tmdb_structure.Film, ...]:
        return hits

    return read


def the_film() -> anibridge.Snapshot:
    return snapshot({"mal:59571": (1333100,)})


def resolve(
    *,
    titles: tuple[str, ...] = (LAST_ATTACK, LAST_ATTACK_JA),
    kind: str | None = "movie",
    year: int | None = 2024,
    films: object = None,
    snapshot_source: anibridge.Snapshot | None = None,
    entry: jikan.Facts | None = None,
    calls: list[int] | None = None,
) -> title_identity.Resolution:
    asked = calls if calls is not None else []
    entry = entry or facts(
        59571,
        "Shingeki no Kyojin Movie: Kanketsu-hen - The Last Attack",
        english=LAST_ATTACK,
    )
    return title_identity.resolve(
        titles,
        kind,
        year,
        films=films or films_of(film()),  # type: ignore[arg-type]
        snapshot=snapshot_source or the_film(),
        facts=lambda mal: asked.append(mal) or entry,
    )


def test_the_film_resolves_through_the_snapshot_s_reverse_edge() -> None:
    """The measured chain: page title -> TMDB 1333100 -> mal:59571, confirmed by MAL."""
    found = resolve()
    assert found.mal_id == 59571
    assert found.anilist_id is None
    assert found.facts is not None
    assert "TMDB film 1333100" in found.proof
    assert "MAL 59571" in found.proof
    assert "'Attack on Titan: The Last Attack'" in found.proof


def test_the_mal_entry_is_read_by_id_and_never_invented() -> None:
    """Only the id the snapshot states is asked for; a search result is not an id."""
    calls: list[int] = []
    resolve(calls=calls)
    assert calls == [59571]


def test_a_film_the_snapshot_does_not_name_is_refused() -> None:
    with pytest.raises(title_identity.IdentityUnresolved) as raised:
        resolve(snapshot_source=snapshot({"mal:1": (999999,)}))
    assert "none of which the AniBridge snapshot names" in str(raised.value)
    assert "1333100" in str(raised.value)


def test_two_mal_entries_claiming_candidate_films_is_ambiguous() -> None:
    """Two TMDB entries both named like the title must not be resolved by coin toss."""
    both = snapshot({"mal:59571": (1333100,), "mal:60000": (1333101,)})
    with pytest.raises(title_identity.IdentityUnresolved) as raised:
        resolve(films=films_of(film(), film(1333101)), snapshot_source=both)
    assert "ambiguous" in str(raised.value)
    assert "59571" in str(raised.value)


def test_a_weak_title_is_refused_even_when_the_search_returns_a_film() -> None:
    """TMDB answers *something* for almost any query; that is not evidence."""
    with pytest.raises(title_identity.IdentityUnresolved) as raised:
        resolve(films=films_of(film(title="Zombieland", original="Zombieland")))
    assert "only weakly" in str(raised.value)


def test_no_film_at_all_names_the_api_and_the_title() -> None:
    with pytest.raises(title_identity.IdentityUnresolved) as raised:
        resolve(films=films_of())
    assert "TMDB names no film released in 2024" in str(raised.value)


def test_a_movie_page_is_not_given_a_television_entry() -> None:
    with pytest.raises(title_identity.IdentityUnresolved) as raised:
        resolve(entry=facts(59571, "Shingeki no Kyojin", kind="TV"))
    assert "is a television series, the page states a movie" in str(raised.value)


def test_the_mal_entry_must_name_the_title_the_page_states() -> None:
    with pytest.raises(title_identity.IdentityUnresolved) as raised:
        resolve(
            entry=facts(
                23390,
                "Kimetsu no Yaiba",
                english="Demon Slayer: Kimetsu no Yaiba",
            )
        )
    assert "does not name this folder" in str(raised.value)


def test_a_page_with_no_title_is_not_searched_at_all() -> None:
    def never(_title: str, _year: int | None) -> tuple[tmdb_structure.Film, ...]:
        raise AssertionError("a page with no title must not reach TMDB")

    with pytest.raises(title_identity.IdentityUnresolved) as raised:
        resolve(titles=(), films=never)
    assert "states no title" in str(raised.value)


def test_mal_wins_when_an_anilist_node_names_the_same_film() -> None:
    """One film, two identities: MAL is the one with a record this tool can read."""
    both = snapshot({"mal:59571": (1333100,), "anilist:174808": (1333100,)})
    found = resolve(snapshot_source=both)
    assert found.mal_id == 59571
    assert found.anilist_id is None


def test_an_anilist_only_film_resolves_without_reading_mal() -> None:
    calls: list[int] = []
    found = resolve(
        snapshot_source=snapshot({"anilist:174808": (1333100,)}),
        calls=calls,
    )
    assert found.mal_id is None
    assert found.anilist_id == 174808
    assert calls == []
    assert "AniList 174808" in found.proof


def test_two_anilist_entries_claiming_candidate_films_is_ambiguous() -> None:
    both = snapshot({"anilist:174808": (1333100,), "anilist:174809": (1333101,)})
    with pytest.raises(title_identity.IdentityUnresolved) as raised:
        resolve(films=films_of(film(), film(1333101)), snapshot_source=both)
    assert "AniList" in str(raised.value)


def test_the_reverse_index_is_built_from_the_nodes_the_snapshot_states() -> None:
    found = snapshot({"mal:59571": (1333100,), "mal:1": (1333100, 7), "anilist:9": (7,)})
    assert found.movie_nodes() == {
        1333100: ("mal:1", "mal:59571"),
        7: ("anilist:9", "mal:1"),
    }

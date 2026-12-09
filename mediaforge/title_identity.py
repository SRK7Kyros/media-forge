"""A folder whose page states no id: find its identity by title, or keep refusing.

The downloader's page is the authority on what a folder is.  When it states neither
a MAL nor an AniList id, the folder has no identity to place *with* - but its own
titles are still evidence, so this module ranks API candidates against them:

- the page's titles (the site's own, then MAL's Japanese one, then its alternative)
  are searched against TMDB's film index, because a folder with no id that is a film
  is a film on TMDB;
- the pinned AniBridge snapshot is the bridge back to MAL: only a TMDB film id that a
  MAL (or AniList) node names is a candidate identity at all - the snapshot's other
  namespaces (``anidb``, ``imdb``) describe the same film and are not identities a
  layout can be placed with;
- exactly one distinct MAL (else AniList) id must survive, the page's own title must
  name that entry (a title ratio at or above :data:`MIN_TITLE`), and the page's kind
  must agree.

No candidate, two identities, a weak title or a kind mismatch is a refusal.  A ranker
may rank and may refuse; it may never invent an id.

The Jikan *search* endpoint cannot be the candidate source on this host: the
self-hosted instance answers every ``/anime?q=`` with HTTP 500 (its MongoDB has no
text index - measured 2026-12-09, `docs/derived-layouts.md`).  MAL is therefore read
by id, the one lookup that never needs that index, and the id itself comes from the
snapshot's reverse edge.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .anibridge import Snapshot
from .jikan import Facts
from .title_match import title_score
from .tmdb_structure import Film

#: A corroboration floor, not the identity: the identity is the snapshot's reverse
#: edge.  The page's own title must still name the film, and then the MAL entry,
#: this closely, so a mapping that points at the wrong entry is refused.
MIN_TITLE = 0.80
#: How many of the page's titles are searched: the site's own, Japanese, English.
MAX_PHRASES = 3
#: How many near misses a refusal names before it stops being readable.
MAX_NAMED = 3


class IdentityUnresolved(RuntimeError):
    """No single, corroborated identity can be read from the folder's titles."""


@dataclass(frozen=True, slots=True)
class Resolution:
    """One folder's identity, the chain that produced it, and MAL's own record."""

    mal_id: int | None
    anilist_id: int | None
    proof: str
    facts: Facts | None = None


@dataclass(frozen=True, slots=True)
class _Hit:
    """A film that survived the title floor, with the phrase and score that won."""

    phrase: str
    film: Film
    score: float
    matched: str


def resolve(
    titles: Sequence[str],
    kind: str | None,
    year: int | None,
    *,
    films: Callable[[str, int | None], Sequence[Film]],
    snapshot: Snapshot,
    facts: Callable[[int], Facts],
) -> Resolution:
    """Rank TMDB film candidates for a title, and accept only one mapped identity."""
    phrases = tuple(dict.fromkeys(title.strip() for title in titles if title.strip()))[
        :MAX_PHRASES
    ]
    if not phrases:
        raise IdentityUnresolved("the page states no title to search by")
    found = _candidates(phrases, year, films)
    if not found:
        when = f" released in {year}" if year is not None else ""
        raise IdentityUnresolved(f"TMDB names no film{when} for {phrases[0]!r}")
    hits, weak = _corroborated(phrases, found)
    if not hits:
        raise IdentityUnresolved(
            f"TMDB's {len(found)} film candidate(s) for {phrases[0]!r} name it only "
            f"weakly (best {weak.score:.2f} against {weak.matched!r}): "
            f"{_named(film for film in found)}"
        )
    index = snapshot.movie_nodes()
    mal_ids = _identities(index, hits, "mal")
    if len(mal_ids) > 1:
        raise IdentityUnresolved(
            f"ambiguous: {len(mal_ids)} MAL entries claim a candidate film "
            f"({', '.join(str(one) for one in mal_ids[:MAX_NAMED])})"
        )
    if mal_ids:
        return _mal(mal_ids[0], phrases, hits, index, kind, facts)
    anilist_ids = _identities(index, hits, "anilist")
    if len(anilist_ids) > 1:
        raise IdentityUnresolved(
            f"ambiguous: {len(anilist_ids)} AniList entries claim a candidate film "
            f"({', '.join(str(one) for one in anilist_ids[:MAX_NAMED])})"
        )
    if not anilist_ids:
        raise IdentityUnresolved(
            f"{len(hits)} TMDB film candidate(s) for {phrases[0]!r}, none of which the "
            f"AniBridge snapshot names: {_named(hit.film for hit in hits)}"
        )
    anilist = anilist_ids[0]
    hit = _best_for(hits, index, f"anilist:{anilist}")
    return Resolution(
        None,
        anilist,
        f"page states no id; {hit.phrase!r} -> TMDB film {hit.film.id} "
        f"{hit.film.title!r} ({_released(hit.film)}) -> AniList {anilist} "
        f"(title {hit.score:.2f} against {hit.matched!r})",
    )


def _mal(
    mal: int,
    phrases: Sequence[str],
    hits: Sequence[_Hit],
    index: dict[int, tuple[str, ...]],
    kind: str | None,
    facts: Callable[[int], Facts],
) -> Resolution:
    entry = facts(mal)
    if kind == "movie" and entry.is_series:
        raise IdentityUnresolved(
            f"MAL {mal} {entry.title!r} is a television series, the page states a movie"
        )
    score, matched = _score(phrases, (*entry.titles, entry.title))
    if score < MIN_TITLE:
        raise IdentityUnresolved(
            f"MAL {mal} {entry.title!r} does not name this folder "
            f"(best title {score:.2f} against {matched!r})"
        )
    hit = _best_for(hits, index, f"mal:{mal}")
    english = (
        f", English {entry.title_english!r}"
        if entry.title_english and entry.title_english != entry.title
        else ""
    )
    proof = (
        f"page states no id; {hit.phrase!r} -> TMDB film {hit.film.id} "
        f"{hit.film.title!r} ({_released(hit.film)}) -> MAL {mal} {entry.title!r}"
        f"{english} (title {score:.2f} against {matched!r})"
    )
    return Resolution(mal, None, proof, entry)


def _candidates(
    phrases: Sequence[str],
    year: int | None,
    films: Callable[[str, int | None], Sequence[Film]],
) -> list[Film]:
    """Every candidate once, keyed by TMDB id, in the order the phrases found it."""
    found: dict[int, Film] = {}
    for phrase in phrases:
        for film in films(phrase, year):
            found.setdefault(film.id, film)
    return list(found.values())


def _corroborated(phrases: Sequence[str], films: Sequence[Film]) -> tuple[list[_Hit], _Hit]:
    """The films whose title clears the floor, plus the best one that did not."""
    out: list[_Hit] = []
    weak: list[_Hit] = []
    for film in films:
        score, matched = _score(phrases, (film.title, film.original_title))
        hit = _Hit(_phrase_for(phrases, film), film, score, matched)
        (out if score >= MIN_TITLE else weak).append(hit)
    return out, max(weak, key=lambda hit: hit.score, default=_Hit("", films[0], 0.0, ""))


def _phrase_for(phrases: Sequence[str], film: Film) -> str:
    """The page title that names this film best; the first one when none stands out."""
    best = max(phrases, key=lambda phrase: title_score(phrase, film.title))
    return best


def _identities(
    index: dict[int, tuple[str, ...]], hits: Sequence[_Hit], namespace: str
) -> list[int]:
    prefix = f"{namespace}:"
    found = {
        int(key[len(prefix) :])
        for hit in hits
        for key in index.get(hit.film.id, ())
        if key.startswith(prefix)
    }
    return sorted(found)


def _best_for(
    hits: Sequence[_Hit], index: dict[int, tuple[str, ...]], identity: str
) -> _Hit:
    named = [hit for hit in hits if identity in index.get(hit.film.id, ())]
    return max(named, key=lambda hit: hit.score)


def _score(phrases: Sequence[str], names: Sequence[str | None]) -> tuple[float, str]:
    best = (0.0, "")
    for left in phrases:
        for right in names:
            if not right:
                continue
            score = title_score(left, right)
            if score > best[0]:
                best = (score, right)
    return best


def _released(film: Film) -> str:
    return film.released.isoformat() if film.released else "no release date"


def _named(films: object) -> str:
    seen = list(films)[:MAX_NAMED]  # type: ignore[call-overload]
    if not seen:
        return "nothing"
    return ", ".join(f"{film.title!r} ({film.id})" for film in seen)


__all__ = [
    "IdentityUnresolved",
    "MAX_NAMED",
    "MAX_PHRASES",
    "MIN_TITLE",
    "Resolution",
    "resolve",
]

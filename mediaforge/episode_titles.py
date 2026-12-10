"""Episode names derived from the provider's labels and TMDB's runtimes.

A provider can serve one TMDB episode as *several* consecutive videos: an
hour-long special becomes two 25-minute files, and every label after it moves
one slot down from the TMDB episode number.  The file name then stops matching
what the file holds, and a library that names items from the provider's labels
(the flat ``Season 01`` an absolute anime folder gets) shows the next episode's
title on the first half.

Nothing here is hand-written.  The width of an episode in labels is its TMDB
``runtime`` over the season's median runtime, rounded; the provider's own label
list says which of those slots it actually serves; and the title of every half
is TMDB's own name with its ``(1/2)``-style marker advanced.  A title whose data
does not support that derivation is refused whole - it keeps the names it had,
and the reason travels in the log.

:func:`align` is pure.  :class:`EpisodeTitleService` is the cache-first TMDB
reader the pipeline hands to a plugin, so an ordinary ``mediaforge sync``
performs the alignment; no snapshot is committed and no episode is named by
hand.
"""

from __future__ import annotations

import json
import logging
import re
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from .anime_map import TMDB_LANGUAGE, FixtureError, is_offline, tmdb_api_key, tmdb_get
from .tmdb_structure import Episode, TmdbError

logger = logging.getLogger(__name__)

#: The widest span one TMDB episode may claim.  Measured on Detective Conan:
#: one episode is five slots (125 minutes over a 25-minute median); six leaves
#: room for a longer one without letting a broken runtime swallow a season.
MAX_PARTS = 6

#: A name's own part marker: ``(1/2)``, ``(3/4)``.  TMDB states the position of
#: the half it lists, so the other halves are arithmetic on it, never guesses.
_PAIR = re.compile(r"\(\s*(\d+)\s*/\s*(\d+)\s*\)")
#: The other marker TMDB uses for a run: ``(1-4)``.
_RUN = re.compile(r"\(\s*(\d+)\s*-\s*(\d+)\s*\)")
#: A trailing marker of either shape, removed when one file holds every half.
_MARKER_TAIL = re.compile(r"\s*\((?:(\d+)\s*/\s*(\d+)|(\d+)\s*-\s*(\d+))\)\s*$")
#: TMDB's own placeholder when an episode has no name at all.
_PLACEHOLDER = re.compile(r"^episod(?:e|io)(?:\s*#?\s*\d+)?$", re.IGNORECASE)

#: The language asked for a name the library's own language leaves as TMDB's
#: placeholder.  Measured on Detective Conan: ``it-IT`` answers ``Episodio 1209``
#: for the 17 newest episodes while ``en-US`` names them, and an unwritten name
#: is what a rebuild with the server's providers off would show as blank.
FALLBACK_LANGUAGE = "en-US"


@dataclass(frozen=True, slots=True)
class LabelName:
    """The TMDB episode one provider label names, and which half it is."""

    episode: int
    part: int
    parts: int
    title: str
    #: The episode's TMDB name with a trailing marker removed - the name of a
    #: single file that holds every half.
    plain: str


@dataclass(frozen=True, slots=True)
class Alignment:
    """Every provider label of one flat season, mapped to a TMDB episode."""

    labels: Mapping[int, LabelName]
    median: float
    width: int
    #: Episodes whose runtime wanted more labels than the provider serves: the
    #: second half was never downloaded, so it consumes no label.
    demoted: tuple[int, ...]

    def title_for(self, start: int, last: int) -> str | None:
        """The name one file takes, from the labels its span covers.

        A file covering every half of a split episode *is* that episode, so it
        takes the plain title; a file covering one half takes that half's name;
        a file spanning several episodes takes the first one's, because the
        first label is the item's own (``episodenumberend`` states the rest).
        """
        names = [self.labels[label] for label in range(start, last + 1) if label in self.labels]
        if not names:
            return None
        first = names[0]
        same = [name for name in names if name.episode == first.episode]
        if (
            first.parts > 1
            and len(same) == len(names)
            and {name.part for name in same} == set(range(1, first.parts + 1))
        ):
            return first.plain
        return first.title


@dataclass(frozen=True, slots=True)
class Refusal:
    """A title the data cannot place; it keeps the names it already had."""

    reason: str


def _norm(name: str) -> str:
    return " ".join(name.casefold().split())


def cache_spot(
    cache: Path, language: str, path: str, params: Mapping[str, str] | None = None
) -> Path:
    """Where one TMDB payload lives in the titles cache.

    Shared with the tests on purpose: the cache is what makes a second pass cost
    no request and an ``MF_OFFLINE`` pass possible, so its layout is a contract.
    """
    query = "&".join(f"{key}={value}" for key, value in sorted((params or {}).items()))
    raw = f"{language}/{path}" + (f"?{query}" if query else "")
    return cache / (re.sub(r"[^A-Za-z0-9_.-]+", "_", raw)[:150] + ".json")


def _year(value: object) -> int | None:
    if not isinstance(value, str) or len(value) < 4:
        return None
    try:
        return int(value[:4])
    except ValueError:
        return None


def plain_name(name: str) -> str:
    """``"Il caso della sonata (1/2)"`` -> ``"Il caso della sonata"``."""
    if _PLACEHOLDER.match(name.strip()):
        return ""
    stripped = _MARKER_TAIL.sub("", name).strip()
    return stripped or name


def part_name(name: str | None, part: int, parts: int) -> str:
    """The name of one half of a split episode.

    TMDB's own marker decides the second half: ``(1/2)`` names part two
    ``(2/2)``, and ``(3/4)`` names it ``(4/4)``.  A doubled episode whose name
    carries **no** marker is named ``"<name> (1/2)"`` / ``"<name> (2/2)"``: both
    files are halves and the marker says so, rather than one carrying a marker
    the other lacks.
    """
    if not name:
        return ""
    if parts == 1:
        return "" if _PLACEHOLDER.match(name.strip()) else name
    if _PLACEHOLDER.match(name.strip()):
        return ""
    match = _PAIR.search(name)
    if match:
        first, last = int(match.group(1)), int(match.group(2))
        if part == 1:
            return name
        if first + part - 1 <= last:
            return name[: match.start()] + f"({first + part - 1}/{last})" + name[match.end() :]
    match = _RUN.search(name)
    if match:
        first = int(match.group(1))
        if part == 1:
            return name
        return name[: match.start()] + f"({first + part - 1})" + name[match.end() :]
    return f"{name} ({part}/{parts})"


def _spans(spans: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    cleaned: list[tuple[int, int]] = []
    for start, last in spans:
        if start < 1 or last < start:
            raise ValueError(f"label span {start}-{last} is not a provider range")
        cleaned.append((start, last))
    if not cleaned:
        raise ValueError("no labels to align")
    return cleaned


def align(episodes: Sequence[Episode], spans: Iterable[tuple[int, int]]) -> Alignment | Refusal:
    """Map every provider label of one flat season onto a TMDB episode.

    ``spans`` are the label ranges the provider actually serves (``(11, 11)``
    for ``E0011``, ``(386, 387)`` for a merged file).  The slot each episode
    takes is ``round(runtime / median)``; a multi-slot episode only consumes its
    extra labels when the provider serves them all, because a half that was
    never downloaded is not a label anybody has to name.  The walk must close at
    the provider's own last label: a one-slot disagreement is a title the data
    cannot place, and it is refused rather than smoothed over.
    """
    ordered = tuple(episodes)
    if not ordered:
        return Refusal("TMDB lists no episode for the season the folder numbers against")
    numbers = [episode.number for episode in ordered]
    if numbers != list(range(1, len(ordered) + 1)):
        gap = next(index + 1 for index, number in enumerate(numbers) if number != index + 1)
        return Refusal(
            f"TMDB episode numbers are not 1..{len(ordered)}: the first gap is at {gap}"
        )
    missing = [episode.number for episode in ordered if not episode.runtime or episode.runtime <= 0]
    if missing:
        shown = ", ".join(str(number) for number in missing[:8])
        return Refusal(
            f"TMDB states no runtime for {len(missing)} of {len(ordered)} episodes "
            f"(first: {shown}); a split cannot be derived without it"
        )
    try:
        labels = _spans(spans)
    except ValueError as exc:
        return Refusal(str(exc))
    width = max(last for _start, last in labels)
    covered: set[int] = set()
    for start, last in labels:
        covered.update(range(start, last + 1))

    median = float(statistics.median(episode.runtime for episode in ordered if episode.runtime))
    if median <= 0:
        return Refusal("the season's median runtime is zero")

    slots: dict[int, LabelName] = {}
    demoted: list[int] = []
    label = 1
    for episode in ordered:
        assert episode.runtime is not None
        want = max(1, round(episode.runtime / median))
        if want > MAX_PARTS:
            return Refusal(
                f"episode {episode.number} runs {episode.runtime} min, {want} slots of "
                f"the {median:g}-minute median - more than {MAX_PARTS}; not a split"
            )
        take = want
        if want > 1 and not all(label + offset in covered for offset in range(want)):
            take = 1
            demoted.append(episode.number)
        for part in range(1, take + 1):
            # A run longer than the provider's own width is still walked, so the
            # closure check below sees it and refuses; only real labels are kept.
            if label <= width:
                slots[label] = LabelName(
                    episode=episode.number,
                    part=part,
                    parts=take,
                    title=part_name(episode.title, part, take),
                    plain=plain_name(episode.title or ""),
                )
            label += 1
    end = label - 1
    if end != width:
        return Refusal(
            f"the runtimes close at {end} labels and the provider numbers {width}"
            + (f" (demoted {demoted})" if demoted else "")
        )
    return Alignment(labels=slots, median=median, width=width, demoted=tuple(demoted))


class EpisodeTitleService:
    """The pipeline's cache-first TMDB reader, in the library's own language.

    Built once per process and handed to every plugin through
    ``PlanContext.titles``.  The first run of a title costs one search, one
    ``/tv/{id}`` and one season payload; afterwards ``state/cache/tmdb-titles``
    answers without the network.  The language is the one the rest of the tool
    writes prose in (``it-IT``): naming an episode in another language would
    overwrite the library's own names with a translation nobody asked for.  With
    ``MF_OFFLINE`` on, a title that is not in the cache is refused - naming is
    the one thing a pass may not guess at.
    """

    def __init__(
        self,
        repo: Path,
        *,
        cache: Path | None = None,
        offline: bool | None = None,
        language: str = TMDB_LANGUAGE,
        refresh: bool = False,
    ) -> None:
        self._repo = repo
        self._cache = (
            cache if cache is not None else repo / "state" / "cache" / "tmdb-titles"
        )
        self._offline = is_offline(repo) if offline is None else offline
        self._language = language
        self._refresh = refresh
        self._memo: dict[tuple[str, int | None], object] = {}
        self._reported: set[tuple[str, int | None]] = set()
        self.requests = 0
        self.cached = 0

    def _get(
        self,
        path: str,
        params: Mapping[str, str] | None = None,
        *,
        language: str | None = None,
    ) -> object:
        language = language or self._language
        spot = cache_spot(self._cache, language, path, params)
        if spot.exists() and not self._refresh:
            try:
                self.cached += 1
                return json.loads(spot.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                logger.warning("tmdb titles cache %s unreadable (%s); refetching", spot, exc)
        if self._offline:
            raise TmdbError(
                f"{path}: not in the cache and MF_OFFLINE is on ({spot}); fetch it once online"
            )
        self.requests += 1
        try:
            body = tmdb_get(
                tmdb_api_key(self._repo), path, params=params, language=language
            )
        except FixtureError as exc:
            raise TmdbError(str(exc)) from exc
        try:
            spot.parent.mkdir(parents=True, exist_ok=True)
            spot.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            logger.warning("tmdb titles cache %s not written: %s", spot, exc)
        return body

    def alignment(
        self, title: str, year: int | None, spans: Iterable[tuple[int, int]]
    ) -> Alignment | Refusal:
        """The alignment for one flat folder, or why it cannot be made."""
        key = (_norm(title), year)
        cached = self._memo.get(key)
        if cached is None:
            try:
                cached = self._episodes(title, year)
            except TmdbError as exc:
                cached = Refusal(f"TMDB: {exc}")
            self._memo[key] = cached
        if isinstance(cached, Refusal):
            if key not in self._reported:
                self._reported.add(key)
                logger.warning(
                    "episode titles refused for %s (%s): %s", title, year or "?", cached.reason
                )
            return cached
        result = align(cached, spans)  # type: ignore[arg-type]
        if isinstance(result, Refusal) and key not in self._reported:
            self._reported.add(key)
            logger.warning(
                "episode titles refused for %s (%s): %s", title, year or "?", result.reason
            )
        return result

    def _episodes(self, title: str, year: int | None) -> tuple[Episode, ...]:
        body = self._get("/search/tv", {"query": title})
        rows = body.get("results") if isinstance(body, dict) else None
        hits = [
            row
            for row in rows or []
            if isinstance(row, dict)
            and isinstance(row.get("id"), int)
            and isinstance(row.get("name"), str)
            and _norm(row["name"]) == _norm(title)
        ]
        if year is not None:
            same = [row for row in hits if _year(row.get("first_air_date")) == year]
            if len(same) == 1:
                hit = same[0]
            elif not same and len(hits) == 1 and _year(hits[0].get("first_air_date")) is None:
                hit = hits[0]
            else:
                raise TmdbError(
                    f"{len(hits)} TMDB series named {title!r}, {len(same)} first aired in {year}"
                )
        elif len(hits) == 1:
            hit = hits[0]
        else:
            raise TmdbError(
                f"{len(hits)} TMDB series named {title!r} and the folder states no year"
            )
        show_id = hit["id"]
        show = self._get(f"/tv/{show_id}")
        listed = {
            row["season_number"]: row.get("episode_count")
            for row in (show.get("seasons") if isinstance(show, dict) else None) or []
            if isinstance(row, dict)
            and isinstance(row.get("season_number"), int)
            and row["season_number"] >= 1
            and row.get("episode_count")
        }
        if list(listed) != [1]:
            raise TmdbError(
                f"TMDB lists ordinary seasons {sorted(listed)}; the provider's labels number "
                "one and the folder does not say which"
            )
        payload = self._get(f"/tv/{show_id}/season/1")
        rows = [
            row
            for row in (payload.get("episodes") if isinstance(payload, dict) else None) or []
            if isinstance(row, dict)
        ]
        numbered = [row for row in rows if isinstance(row.get("episode_number"), int)]
        if len(numbered) != listed[1]:
            raise TmdbError(
                f"TMDB season 1 lists {listed[1]} episodes and answers {len(numbered)}"
            )
        episodes = tuple(
            Episode(
                season=1,
                number=row["episode_number"],
                air=None,
                title=(
                    row["name"]
                    if isinstance(row.get("name"), str) and row["name"].strip()
                    else None
                ),
                runtime=(
                    row["runtime"]
                    if isinstance(row.get("runtime"), int) and row["runtime"] > 0
                    else None
                ),
                tmdb=row.get("id") if isinstance(row.get("id"), int) else None,
            )
            for row in sorted(numbered, key=lambda item: item["episode_number"])
        )
        return self._named(show_id, episodes)

    def _named(self, show_id: int, episodes: tuple[Episode, ...]) -> tuple[Episode, ...]:
        """Name every episode TMDB only has as a placeholder in the library's language.

        ``it-IT`` answers ``Episodio 1209`` for the newest 17 Conan episodes while
        ``en-US`` names every one; a placeholder is not a name, and writing none
        leaves the item blank on a rebuild.  The fallback language is asked once
        for the whole season and only the unnamed numbers are taken from it.  An
        episode no language names stays unnamed, and a fallback that cannot be
        read (offline, cache miss) leaves the placeholders as they are.
        """
        unnamed = {e.number for e in episodes if not e.title or _PLACEHOLDER.match(e.title.strip())}
        if not unnamed or self._language == FALLBACK_LANGUAGE:
            return episodes
        try:
            payload = self._get(f"/tv/{show_id}/season/1", language=FALLBACK_LANGUAGE)
        except TmdbError as exc:
            logger.warning(
                "tmdb episode names in %s unavailable for tv/%s: %s",
                FALLBACK_LANGUAGE,
                show_id,
                exc,
            )
            return episodes
        rows = (payload.get("episodes") if isinstance(payload, dict) else None) or []
        names = {
            row["episode_number"]: row["name"].strip()
            for row in rows
            if isinstance(row, dict)
            and isinstance(row.get("episode_number"), int)
            and isinstance(row.get("name"), str)
            and row["name"].strip()
            and not _PLACEHOLDER.match(row["name"].strip())
        }
        taken = {
            episode.number: names[episode.number]
            for episode in episodes
            if episode.number in unnamed and episode.number in names
        }
        if not taken:
            return episodes
        logger.info(
            "episode names for tv/%s: %d of %d unnamed in %s taken from %s",
            show_id,
            len(taken),
            len(unnamed),
            self._language,
            FALLBACK_LANGUAGE,
        )
        return tuple(
            replace(episode, title=taken[episode.number])
            if episode.number in taken
            else episode
            for episode in episodes
        )


__all__ = [
    "MAX_PARTS",
    "Alignment",
    "EpisodeTitleService",
    "LabelName",
    "Refusal",
    "align",
    "part_name",
    "plain_name",
]

"""Give a series tile the poster Jellyfin cannot fetch for it.

Some clone folders are arcs, parts or a film in a tv library - "Demon Slayer -
Kimetsu no Yaiba Hashira Training Arc", "Haikyu!! Movie - The Dumpster Battle",
"Jujutsu Kaisen 3 - The Culling Game Part 1". Jellyfin searches TMDB with the
folder name, finds no series, stores no provider id, and therefore has nothing
to ask for an image either: the tile is blank. Measured 2026-12-09 on this host,
15 of the 42 anime series carried an empty ``ProviderIds`` for that reason.

media-forge writes no artwork, so nothing here repairs that on its own, and the
``poster.jpg`` files that do exist beside those folders today were placed by
hand: rename a title folder, or rebuild the clone, and the blank tile is back.
This module is the deliberate, networked half that makes it reproducible. It
asks TMDB for the title and writes ``poster.jpg`` beside the folder, where a
local image always beats a remote provider in Jellyfin.

The target set is the server's own answer, never a guess from a name: an item
whose ``ProviderIds`` is empty is exactly one Jellyfin could not resolve. A
folder that already holds a poster is reported ``kept`` and left untouched, so
a second run writes nothing; ``refresh`` is the only thing that rewrites one.
Nothing is written outside the clone library, which keeps a title folder that
is itself a link to another volume from landing a file in a source tree.
"""

from __future__ import annotations

import re
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import anime_map, fsutil
from .jellyfin import LibraryItem

POSTER_NAME = "poster.jpg"
IMAGE_URL = "https://image.tmdb.org/t/p/w780{path}"

#: What the command may report for one folder. ``WROTE`` means the file is on
#: disk now; ``WOULD_WRITE`` is the same decision with ``dry_run`` on.
WROTE = "wrote"
WOULD_WRITE = "would-write"
KEPT = "kept"
NO_MATCH = "no-match"
NO_ART = "no-art"
FAILED = "failed"

SEARCH_KINDS = frozenset({"tv", "movie"})
#: A trailing qualifier an arc folder adds after its show: dropping it is what
#: turns "Haikyu!! 4 Part 2" into a query TMDB can answer.
DROP_TOKENS = frozenset({"arc", "part", "movie", "final", "series", "season"})
#: A match must cover at least half the query and half its own name, scored out
#: of 100 before the year and poster bonuses. Below this, a name is only noise.
MIN_SCORE = 60
YEAR_SLACK = 1

FetchJson = Callable[[str, Mapping[str, str]], Mapping[str, Any]]
FetchBytes = Callable[[str], bytes]

_YEAR_AT_END = re.compile(r"\s*\((\d{4})\)\s*$")


@dataclass(frozen=True, slots=True)
class Target:
    library: str
    name: str
    folder: Path


@dataclass(frozen=True, slots=True)
class Outcome:
    target: Target
    status: str
    detail: str


def targets(
    library: str, items: Iterable[LibraryItem], library_root: Path
) -> list[Target]:
    """The items Jellyfin could not resolve, in folder order, never outside the clone."""
    found: list[Target] = []
    for item in items:
        if item.provider_ids or item.kind not in ("Series", "Movie"):
            continue
        folder = Path(item.path)
        if not folder.is_dir() or not inside(folder, library_root):
            continue
        found.append(Target(library=library, name=item.name, folder=folder))
    return found


def inside(path: Path, root: Path) -> bool:
    """True when ``path`` lives under ``root`` *after* resolving links.

    Resolution is the point: a clone title folder may be a link to another
    volume, and a poster written through it would land in that volume's tree.
    """
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def split_year(folder_name: str) -> tuple[str, str]:
    """``'Haikyu!! 4 Part 2 (2020)'`` -> ``('Haikyu!! 4 Part 2', '2020')``."""
    match = _YEAR_AT_END.search(folder_name)
    if not match:
        return folder_name.strip(), ""
    return folder_name[: match.start()].strip(), match.group(1)


def words(text: object) -> list[str]:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").casefold()).split()


def tokens(text: object) -> frozenset[str]:
    return frozenset(words(text))


def candidates(title: str) -> list[str]:
    """Queries to try, most specific first.

    The full title, then each shorter `` - `` prefix, then those with a trailing
    numeric or qualifier word dropped. That ladder is what resolves an arc to
    the show it belongs to without a hand-written mapping.
    """
    segments = [part.strip() for part in title.split(" - ") if part.strip()]
    found: list[str] = []
    for count in range(len(segments), 0, -1):
        head = " - ".join(segments[:count])
        for text in (head, *_trimmed(head)):
            if text and text not in found:
                found.append(text)
    return found


def _trimmed(text: str) -> list[str]:
    words = text.split()
    trimmed: list[str] = []
    while len(words) > 1 and (words[-1].isdigit() or words[-1].casefold() in DROP_TOKENS):
        words = words[:-1]
        trimmed.append(" ".join(words))
    return trimmed


def score(entry: Mapping[str, Any], *, query: str, year: str) -> int:
    """How well one search result answers one query, 0 for unrelated.

    A result must cover at least half the query, and either half its own name or
    start with the query's words in order - that second branch is what lets the
    short query ``'Demon Slayer'`` reach ``'Demon Slayer: Kimetsu no Yaiba'``
    while a long unrelated title that merely contains the words stays out. Each
    of the four title fields is scored on its own tokens, never on their union,
    so a translation cannot borrow relevance from an original title.
    """
    wanted_words = words(query)
    wanted = frozenset(wanted_words)
    best = 0
    for field in ("name", "title", "original_name", "original_title"):
        name_words = words(entry.get(field))
        name_tokens = frozenset(name_words)
        if not name_tokens:
            continue
        shared = len(name_tokens & wanted)
        if not shared:
            continue
        covered_query = shared / len(wanted)
        covered_name = shared / len(name_tokens)
        if covered_query < 0.5:
            continue
        if covered_name < 0.5 and name_words[: len(wanted_words)] != wanted_words:
            continue
        total = round(100 * (0.6 * covered_query + 0.4 * covered_name))
        total += _year_bonus(entry, year)
        if str(entry.get("poster_path") or "").strip():
            total += 2
        best = max(best, total)
    return best


def _year_bonus(entry: Mapping[str, Any], year: str) -> int:
    date = str(entry.get("first_air_date") or entry.get("release_date") or "")
    if not (date[:4].isdigit() and year.isdigit()):
        return 0
    delta = abs(int(date[:4]) - int(year))
    if delta == 0:
        return 10
    return 4 if delta <= YEAR_SLACK else 0


def pick(
    results: Iterable[Mapping[str, Any]], *, query: str, year: str
) -> Mapping[str, Any] | None:
    """The most confident result, poster or not: a scored title with no art is
    reported as such instead of being hidden behind a weaker one that has it."""
    ranked: list[tuple[int, float, Mapping[str, Any]]] = []
    for entry in results:
        if str(entry.get("media_type") or "") not in SEARCH_KINDS:
            continue
        points = score(entry, query=query, year=year)
        if points >= MIN_SCORE:
            ranked.append((points, _popularity(entry), entry))
    if not ranked:
        return None
    ranked.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return ranked[0][2]


def _popularity(entry: Mapping[str, Any]) -> float:
    try:
        return float(entry.get("popularity") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def resolve(
    fetch_json: FetchJson, *, title: str, year: str
) -> tuple[Mapping[str, Any] | None, str]:
    """Walk :func:`candidates` until one query gets a confident answer.

    Each query is scored against the *query*, never against the whole folder
    name: that is what lets the ladder work at all, since a short query like
    ``'Solo Leveling'`` only looks weak next to the arc it belongs to.
    """
    for query in candidates(title):
        payload = fetch_json("/search/multi", {"query": query, "include_adult": "false"})
        entry = pick(payload.get("results") or [], query=query, year=year)
        if entry is not None:
            return entry, query
    return None, ""


def apply(
    chosen: Iterable[Target],
    *,
    fetch_json: FetchJson,
    fetch_bytes: FetchBytes,
    refresh: bool = False,
    dry_run: bool = False,
) -> list[Outcome]:
    """Write a poster for every target that lacks one. One failure never stops the run."""
    outcomes: list[Outcome] = []
    for target in chosen:
        outcomes.append(
            _one(
                target,
                fetch_json=fetch_json,
                fetch_bytes=fetch_bytes,
                refresh=refresh,
                dry_run=dry_run,
            )
        )
    return outcomes


def _one(
    target: Target,
    *,
    fetch_json: FetchJson,
    fetch_bytes: FetchBytes,
    refresh: bool,
    dry_run: bool,
) -> Outcome:
    image = target.folder / POSTER_NAME
    if not refresh and _has_bytes(image):
        return Outcome(target, KEPT, f"{POSTER_NAME} is already there")
    title, year = split_year(target.folder.name)
    try:
        entry, query = resolve(fetch_json, title=title, year=year)
        if entry is None:
            return Outcome(target, NO_MATCH, "TMDB has no series or film matching the name")
        label = describe(entry)
        remote = str(entry.get("poster_path") or "").strip()
        if not remote:
            return Outcome(target, NO_ART, f"{label} has no poster on TMDB")
        if dry_run:
            return Outcome(target, WOULD_WRITE, f"{label} via {query!r}")
        data = fetch_bytes(IMAGE_URL.format(path=remote))
        if not looks_like_image(data):
            return Outcome(target, NO_ART, f"{label}: TMDB did not answer with a JPEG")
        fsutil.atomic_write_bytes(image, data)
        return Outcome(target, WROTE, f"{label} via {query!r}")
    except Exception as exc:  # noqa: BLE001 - one title must never stop the run
        return Outcome(target, FAILED, f"{type(exc).__name__}: {exc}")


def _has_bytes(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def looks_like_image(data: bytes) -> bool:
    """A JPEG, and nothing else: an error page is never saved as a poster."""
    return data[:3] == b"\xff\xd8\xff"


def describe(entry: Mapping[str, Any]) -> str:
    kind = str(entry.get("media_type") or "?")
    name = str(entry.get("name") or entry.get("title") or "").strip()
    date = str(entry.get("first_air_date") or entry.get("release_date") or "")
    year = f" {date[:4]}" if date[:4].isdigit() else ""
    return f"tmdb {kind} {name!r}{year}"


def tmdb_client(api_key: str, timeout_s: float = 15.0) -> FetchJson:
    """The reader this command uses. English on purpose: a folder name written in
    English must not be matched against an Italian translation of the same show."""

    def fetch(path: str, params: Mapping[str, str]) -> Mapping[str, Any]:
        return anime_map.tmdb_get(
            api_key, path, params=params, language="en-US", timeout_s=timeout_s
        )

    return fetch


def fetch_image(url: str, *, timeout_s: float = 30.0) -> bytes:
    """One poster as JPEG bytes.

    ``image.tmdb.org`` negotiates the format, and it answers WebP for a request
    that advertises it - measured 2026-12-09: the same URL gave 240123 bytes of
    JPEG for ``image/jpeg`` and 179368 bytes of RIFF/WebP for
    ``image/jpeg,image/png,image/webp``. Both were saved as ``poster.jpg`` and
    only one of them is a JPEG, so the request asks for JPEG and the caller
    checks the bytes it got.
    """
    request = urllib.request.Request(url)
    request.add_header("Accept", "image/jpeg")
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            return response.read()
    except urllib.error.URLError as exc:
        raise OSError(f"{url}: {exc}") from exc

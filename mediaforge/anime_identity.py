"""Which anime a source folder is - answered by the downloader, never by its name.

The source tree is the downloader's: one folder per title, and nothing inside the
folder states an anime id.  The id is not guessed from the folder name (``Attack
on Titan 3`` is a name, not a number); it is read from the downloader's own cache
(``library.json``, the entry it wrote under ``<root>/<folder>``), then from that
entry's episode URL, then from the anime page's Inertia payload, which carries
MAL's id for the title it shows.  A folder that does not resolve is a *reported
refusal*: no title is ever placed by resemblance.  A page that states no id at all
keeps its own titles, which :mod:`mediaforge.title_identity` may rank API candidates
with - and may still refuse.

Two other things only the filesystem can answer: how many ordinary episodes the
folder holds (the window's length) and which files are specials.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from typing import Any

from .naming import parse

logger = logging.getLogger(__name__)

VIDEO_SUFFIXES = frozenset({".mkv", ".mp4"})
PAGE_RE = re.compile(r"^(?P<base>https?://[^/]+/anime/(?P<slug>[^/]+))/[^/]+$")
BOOT_MARKER = 'data-page="'
USER_AGENT = "Mozilla/5.0 (media-forge layout derivation)"

#: The page keys that name a title, in the order a title search should try them:
#: the site's own name, then MAL's Japanese one, then the alternatives it states.
TITLE_KEYS = ("title", "title_ja", "title_english", "title_it")
#: The refusal a page earns when it states neither id.  One string, because the
#: reviewed expectation list keys on the reason and a reworded message must not
#: silently stop matching (`docs/derived-layouts.md`).
NO_PAGE_ID = "the anime page's payload carries no mal_id and no anilist_id"


class IdentityError(RuntimeError):
    """A folder's anime id cannot be established from the downloader's records."""


@dataclass(frozen=True, slots=True)
class Folder:
    """One source folder: its anime id when it has one, and what it holds."""

    name: str
    path: Path
    mal_id: int | None
    ordinary: int
    specials: tuple[str, ...]
    reason: str | None = None
    labels: tuple[int, ...] = ()
    source_id: str | None = None
    anilist_id: int | None = None
    titles: tuple[str, ...] = ()
    kind: str | None = None
    year: int | None = None

    @property
    def arriving(self) -> bool:
        """No video at all: the download has not landed yet."""
        return self.ordinary == 0 and not self.specials

    @property
    def identity(self) -> str | None:
        """The key the snapshot is read by: ``mal:<id>`` or ``anilist:<id>``."""
        if self.mal_id is not None:
            return f"mal:{self.mal_id}"
        if self.anilist_id is not None:
            return f"anilist:{self.anilist_id}"
        return None


def census(path: Path) -> tuple[tuple[int, ...], tuple[str, ...]]:
    """The episode label of every ordinary file, and the specials' names.

    The labels are the numbers the provider itself states (``- E0185-E0188``
    yields 185), by the planner's own rules: an ``E00`` file is not an episode
    (:mod:`mediaforge.naming.derived` places it with the first season under its
    own label), so it is only counted here if it starts at 1.
    """
    labels: list[int] = []
    specials: list[str] = []
    try:
        entries = sorted(path.iterdir())
    except OSError as exc:
        raise IdentityError(f"{path.name}: cannot be read ({exc})") from exc
    for entry in entries:
        if not entry.is_file() or entry.suffix.lower() not in VIDEO_SUFFIXES:
            continue
        span = parse.absolute_span(entry.name)
        if span is not None and span[0] >= 1:
            labels.append(span[0])
        elif parse.special_index(entry.name) is not None:
            specials.append(entry.name)
    return tuple(labels), tuple(specials)


def entry(entries: Mapping[str, Any], folder: str) -> tuple[str, Any]:
    """The one ``library.json`` entry that names this folder, or a refusal.

    The key is ``<root>/<folder>``; the root half is the downloader's plugin id,
    not something this tool may assume, so the folder half decides.  Two roots
    carrying the same folder name with different entries are ambiguous.
    """
    wanted = " ".join(folder.split()).casefold()
    found = [
        (key, value)
        for key, value in entries.items()
        if isinstance(key, str) and " ".join(key.rsplit("/", 1)[-1].split()).casefold() == wanted
    ]
    if not found:
        raise IdentityError(f"no entry for {folder!r} in the downloader's library.json")
    if len(found) > 1:
        raise IdentityError(
            f"{len(found)} library.json entries name {folder!r}: "
            + ", ".join(sorted(key for key, _value in found))
        )
    return found[0]


def page(entry_value: Any) -> str:
    """The anime page every episode of one entry points at."""
    episodes = entry_value.get("episodes") if isinstance(entry_value, dict) else None
    pages: set[str] = set()
    for row in episodes or []:
        if not isinstance(row, (list, tuple)) or len(row) < 3:
            continue
        url = row[2]
        if not isinstance(url, str):
            continue
        match = PAGE_RE.match(url.strip())
        if match is None:
            continue
        pages.add(match.group("base"))
    if not pages:
        raise IdentityError("the downloader's entry names no anime page")
    if len(pages) > 1:
        raise IdentityError(
            f"the downloader's entry spans {len(pages)} anime pages: "
            + ", ".join(sorted(pages))
        )
    return next(iter(pages))


def page_props(document: str) -> dict[str, Any]:
    """The Inertia ``props`` of a rendered anime page."""
    at = document.find(BOOT_MARKER)
    if at < 0:
        raise IdentityError("the anime page carries no Inertia payload")
    text = document[at + len(BOOT_MARKER) :]
    decoder = json.JSONDecoder()
    for candidate in (text, unescape(text)):
        try:
            payload, _end = decoder.raw_decode(candidate)
        except ValueError:
            continue
        if isinstance(payload, dict):
            props = payload.get("props")
            return props if isinstance(props, dict) else {}
    raise IdentityError("the anime page's Inertia payload is not readable")


def page_facts(document: str) -> tuple[int | None, int | None, dict[str, Any]]:
    """``props.anime``'s ids and the titles the page states; either id may be absent.

    The ids are the identity.  The titles are kept even when both are missing,
    because a folder with no id is still a named title and a title is the only
    evidence a search can rank against (:mod:`mediaforge.title_identity`).
    """
    anime = page_props(document).get("anime")
    if not isinstance(anime, dict):
        raise IdentityError("the anime page's payload carries no 'anime' object")
    mal = _positive(anime.get("mal_id"))
    anilist = _positive(anime.get("anilist_id"))
    facts: dict[str, Any] = {
        key: anime[key].strip()
        for key in TITLE_KEYS
        if isinstance(anime.get(key), str) and anime[key].strip()
    }
    kind = anime.get("type")
    if isinstance(kind, str) and kind.strip():
        facts["kind"] = kind.strip().lower()
    year = anime.get("year")
    if isinstance(year, int) and not isinstance(year, bool):
        facts["year"] = year
    return mal, anilist, facts


def anime_ids(document: str) -> tuple[int | None, int | None, dict[str, Any]]:
    """``props.anime``'s MAL and AniList ids, plus the titles the page states.

    The downloader's own payload decides, and it answers one of three ways: a MAL
    id, a MAL id *and* an AniList id, or - for a title MAL files as one entry and
    AniList as two - ``mal_id: null`` with the AniList id alone.  Only a page that
    states neither is refused here: the snapshot is keyed by exactly these two.
    """
    mal, anilist, titles = page_facts(document)
    if mal is None and anilist is None:
        raise IdentityError(NO_PAGE_ID)
    return mal, anilist, titles


def titles_of(page: Mapping[str, Any]) -> tuple[str, ...]:
    """The page's titles in search order, de-duplicated, ready for a title ranker."""
    found = [
        page[key].strip()
        for key in TITLE_KEYS
        if isinstance(page.get(key), str) and page[key].strip()
    ]
    return tuple(dict.fromkeys(found))


def kind_of(page: Mapping[str, Any]) -> str | None:
    kind = page.get("kind")
    return kind if isinstance(kind, str) and kind else None


def year_of(page: Mapping[str, Any]) -> int | None:
    year = page.get("year")
    return year if isinstance(year, int) and not isinstance(year, bool) else None


def _positive(value: object) -> int | None:
    return value if isinstance(value, int) and value >= 1 else None


def mal_id(document: str) -> tuple[int, dict[str, Any]]:
    """``props.anime.mal_id`` plus the titles, for a page that must state one."""
    mal, _anilist, titles = anime_ids(document)
    if mal is None:
        raise IdentityError("the anime page's payload carries no mal_id")
    return mal, titles


def _slug(url: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", url)[:140]


def _fetch(url: str, timeout: float) -> str:
    import urllib.request

    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", "replace")


class Pages:
    """A cache-first reader of the anime pages the downloader links to."""

    def __init__(
        self,
        cache: Path,
        *,
        refresh: bool = False,
        timeout: float = 45.0,
        fetch: Callable[[str, float], str] | None = None,
    ) -> None:
        self._cache = cache
        self._refresh = refresh
        self._timeout = timeout
        self._fetch = fetch or _fetch
        self.requests = 0
        self.cached = 0

    def read(self, url: str) -> tuple[int | None, int | None, dict[str, Any]]:
        spot = self._cache / (_slug(url) + ".json")
        if spot.exists() and not self._refresh:
            try:
                document = json.loads(spot.read_text(encoding="utf-8"))
                mal = _positive(document.get("mal_id"))
                anilist = _positive(document.get("anilist_id"))
                if mal is not None or anilist is not None or document.get("no_identity") is True:
                    self.cached += 1
                    return mal, anilist, dict(document)
                logger.warning("anime page cache %s names no id; refetching", spot)
            except (OSError, ValueError) as exc:
                logger.warning("anime page cache %s unreadable (%s); refetching", spot, exc)
        self.requests += 1
        try:
            document = self._fetch(url, self._timeout)
        except Exception as exc:  # noqa: BLE001 - any transport failure is one refusal
            raise IdentityError(f"{url}: {exc}") from exc
        mal, anilist, facts = page_facts(document)
        stored = {
            "mal_id": mal,
            "anilist_id": anilist,
            "url": url,
            "no_identity": mal is None and anilist is None,
            **facts,
        }
        try:
            spot.parent.mkdir(parents=True, exist_ok=True)
            spot.write_text(json.dumps(stored, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            logger.warning("anime page cache %s not written: %s", spot, exc)
        return mal, anilist, stored


def hydrate(
    root: Path,
    library: Path,
    pages: Pages,
) -> tuple[list[Folder], list[Folder]]:
    """Every title folder in ``root`` with the anime id the downloader states.

    Returns ``(folders, refused)``; a folder in ``refused`` carries the reason in
    ``Folder.reason`` and is never used to place anything.
    """
    try:
        document = json.loads(library.read_text(encoding="utf-8"))
    except OSError as exc:
        raise IdentityError(f"{library}: {exc}") from exc
    except ValueError as exc:
        raise IdentityError(f"{library}: not valid JSON ({exc})") from exc
    entries = document.get("entries") if isinstance(document, dict) else None
    if not isinstance(entries, dict):
        raise IdentityError(f"{library}: no 'entries' object")
    try:
        titles = sorted(path for path in root.iterdir() if path.is_dir())
    except OSError as exc:
        raise IdentityError(f"{root}: {exc}") from exc

    folders: list[Folder] = []
    refused: list[Folder] = []
    for path in titles:
        try:
            labels, specials = census(path)
        except IdentityError as exc:
            refused.append(Folder(path.name, path, None, 0, (), str(exc)))
            continue
        ordinary = len(labels)
        if ordinary == 0 and not specials:
            folders.append(Folder(path.name, path, None, 0, (), labels=labels))
            continue
        try:
            _key, value = entry(entries, path.name)
            url = page(value)
            mal, anilist, page_document = pages.read(url)
        except IdentityError as exc:
            refused.append(Folder(path.name, path, None, ordinary, specials, str(exc), labels))
            continue
        identity = {
            "source_id": url.rsplit("/", 1)[-1],
            "anilist_id": anilist,
            "titles": titles_of(page_document),
            "kind": kind_of(page_document),
            "year": year_of(page_document),
        }
        if mal is None and anilist is None:
            refused.append(
                Folder(
                    path.name, path, None, ordinary, specials, NO_PAGE_ID, labels, **identity
                )
            )
            continue
        folders.append(Folder(path.name, path, mal, ordinary, specials, labels=labels, **identity))
    return folders, refused


__all__ = [
    "Folder",
    "IdentityError",
    "NO_PAGE_ID",
    "Pages",
    "TITLE_KEYS",
    "anime_ids",
    "census",
    "entry",
    "hydrate",
    "kind_of",
    "mal_id",
    "page",
    "page_facts",
    "page_props",
    "titles_of",
    "year_of",
]

"""The MyAnimeList facts this tool needs, read through Jikan.

MAL owns *identity and order*: which provider entry is which anime, how many
episodes it published, when they aired, and which entries are its prequels and
sequels.  It never owns the *shape* of a library - that is TMDB's season list
(:mod:`mediaforge.tmdb_structure`) - so this module deliberately answers only
those questions.

The client is a thin, cache-first reader of the Jikan v4 API.  Every payload is
kept on disk under the repository's own state directory, so a rerun costs no
requests at all and the derivation is reproducible offline; ``--refresh`` is the
only path that goes back to the network for an answer already held.  A private
instance (``MAL_JIKAN_BASE`` + ``MAL_JIKAN_API_KEY``) is used when configured,
the public one otherwise.

No key is ever logged or written into the cache: the cache path is built from
the request path alone.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from .config import merged_env

logger = logging.getLogger(__name__)

BASE_NAME = "MAL_JIKAN_BASE"
KEY_NAME = "MAL_JIKAN_API_KEY"
PUBLIC_BASE = "https://api.jikan.moe/v4"
OFFLINE_SWITCH = "MF_OFFLINE"

#: The public Jikan instance asks for no more than three requests a second.
PAUSE_SECONDS = 1.1
#: A response that is still refused after these attempts is reported, not retried.
ATTEMPTS = 4


class JikanError(RuntimeError):
    """Jikan could not answer, or answered something this tool cannot read."""


@dataclass(frozen=True, slots=True)
class Relation:
    """One MAL relation edge: ``Sequel`` -> the next series, and so on."""

    kind: str
    mal_id: int
    type: str | None
    name: str


@dataclass(frozen=True, slots=True)
class Facts:
    """What MAL states about one anime entry. Everything else is TMDB's."""

    mal_id: int
    title: str
    title_english: str | None
    type: str | None
    episodes: int | None
    aired_from: date | None
    aired_to: date | None
    relations: tuple[Relation, ...]

    @property
    def titles(self) -> tuple[str, ...]:
        """Search phrases, best first: the English title, then MAL's own."""
        seen: list[str] = []
        for title in (self.title_english, self.title):
            if title and title.strip() and title.strip() not in seen:
                seen.append(title.strip())
        return tuple(seen)

    @property
    def is_series(self) -> bool:
        """Only a TV run is a window in a show's season list; a film is its own item."""
        return (self.type or "").lower() == "tv"

    @property
    def airing(self) -> bool:
        return self.episodes is None


def base_url(repo: Path) -> str:
    """``MAL_JIKAN_BASE``, the public instance when unset."""
    return (merged_env(repo).get(BASE_NAME, "") or PUBLIC_BASE).strip().rstrip("/")


def api_key(repo: Path) -> str:
    """``MAL_JIKAN_API_KEY``; empty means the backend needs none."""
    return merged_env(repo).get(KEY_NAME, "").strip()


def is_offline(repo: Path) -> bool:
    return merged_env(repo).get(OFFLINE_SWITCH, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _day(value: object) -> date | None:
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None


def parse_facts(payload: object, *, mal_id: int, source: str = "<jikan>") -> Facts:
    """Validate one ``/anime/{id}`` answer into :class:`Facts`."""
    if not isinstance(payload, dict):
        raise JikanError(f"{source}: expected an object")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise JikanError(f"{source}: 'data' must be an object")
    answered = data.get("mal_id")
    if answered != mal_id:
        raise JikanError(f"{source}: answered mal_id {answered!r}, asked for {mal_id}")
    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        raise JikanError(f"{source}: no title")
    episodes = data.get("episodes")
    if episodes is not None and (not isinstance(episodes, int) or episodes < 1):
        episodes = None
    aired = data.get("aired") if isinstance(data.get("aired"), dict) else {}
    relations: list[Relation] = []
    for raw in data.get("relations") or []:
        if not isinstance(raw, dict):
            continue
        kind = raw.get("relation")
        for entry in raw.get("entry") or []:
            if not isinstance(entry, dict):
                continue
            other = entry.get("mal_id")
            if not isinstance(other, int) or other < 1:
                continue
            relations.append(
                Relation(
                    kind=kind if isinstance(kind, str) else "",
                    mal_id=other,
                    type=entry.get("type") if isinstance(entry.get("type"), str) else None,
                    name=entry.get("name") if isinstance(entry.get("name"), str) else "",
                )
            )
    english = data.get("title_english")
    return Facts(
        mal_id=mal_id,
        title=title.strip(),
        title_english=english.strip() if isinstance(english, str) and english.strip() else None,
        type=data.get("type") if isinstance(data.get("type"), str) else None,
        episodes=episodes,
        aired_from=_day(aired.get("from")),
        aired_to=_day(aired.get("to")),
        relations=tuple(relations),
    )


def _slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", path.strip("/"))[:120] or "root"


class Client:
    """A cache-first Jikan reader. One instance per run."""

    def __init__(
        self,
        *,
        base: str = PUBLIC_BASE,
        key: str = "",
        cache: Path,
        offline: bool = False,
        refresh: bool = False,
        pause: float = PAUSE_SECONDS,
        timeout: float = 45.0,
        opener: object | None = None,
        sleep: object | None = None,
    ) -> None:
        self._base = base.rstrip("/")
        self._key = key
        self._cache = cache
        self._offline = offline
        self._refresh = refresh
        self._pause = pause
        self._timeout = timeout
        self._open = opener or urllib.request.urlopen
        self._sleep = sleep or time.sleep
        self.requests = 0
        self.cached = 0

    def _path(self, path: str) -> Path:
        return self._cache / (_slug(path) + ".json")

    def payload(self, path: str) -> object:
        """One answer, from the cache when it holds one."""
        spot = self._path(path)
        if spot.exists() and not self._refresh:
            try:
                self.cached += 1
                return json.loads(spot.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                logger.warning("jikan cache %s unreadable (%s); refetching", spot, exc)
        if self._offline:
            raise JikanError(f"{path}: no cached answer and MF_OFFLINE is set")
        body = self._fetch(path)
        self._store(spot, body)
        return body

    def _store(self, spot: Path, body: object) -> None:
        try:
            spot.parent.mkdir(parents=True, exist_ok=True)
            spot.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            logger.warning("jikan cache %s not written: %s", spot, exc)

    def _fetch(self, path: str) -> object:
        url = self._base + path
        headers = {"Accept": "application/json"}
        if self._key:
            headers["X-Api-Key"] = self._key
        last = ""
        for attempt in range(ATTEMPTS):
            self.requests += 1
            request = urllib.request.Request(url, headers=headers)
            try:
                with self._open(request, timeout=self._timeout) as response:
                    body = json.load(response)
                self._sleep(self._pause)
                return body
            except urllib.error.HTTPError as exc:
                last = f"HTTP {exc.code}"
                if exc.code == 429:
                    self._sleep(4.0 * (attempt + 1))
                    continue
                raise JikanError(f"{path}: {last}") from exc
            except urllib.error.URLError as exc:
                last = str(exc.reason)
                self._sleep(2.0 * (attempt + 1))
            except ValueError as exc:
                raise JikanError(f"{path}: not JSON ({exc})") from exc
        raise JikanError(f"{path}: gave up after {ATTEMPTS} attempts ({last})")

    def facts(self, mal_id: int) -> Facts:
        """MAL's own record of one entry, through ``/anime/{id}/full``."""
        path = f"/anime/{mal_id}/full"
        return parse_facts(self.payload(path), mal_id=mal_id, source=path)


__all__ = [
    "BASE_NAME",
    "KEY_NAME",
    "PUBLIC_BASE",
    "Client",
    "Facts",
    "JikanError",
    "Relation",
    "api_key",
    "base_url",
    "is_offline",
    "parse_facts",
]

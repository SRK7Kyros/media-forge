"""Talking to Jellyfin, and never letting it break a run.

An empty API key disables the whole subsystem: the clone tree must stay fully
usable with Jellyfin stopped, uninstalled or unconfigured.

The two payload parsers are module-level and take bytes, so the whole reading
side is testable from a captured response with no server and no library.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path


class JellyfinError(RuntimeError):
    """Jellyfin answered with an error or was unreachable."""


@dataclass(frozen=True, slots=True)
class LibraryRef:
    name: str
    item_id: str
    collection_type: str
    #: The folders Jellyfin itself says this library is; a second one is a tree
    #: this tool never writes, whatever the clone tree says.
    locations: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ItemRef:
    item_id: str
    name: str
    kind: str
    path: str


@dataclass(frozen=True, slots=True)
class LibraryItem:
    """One item that names a path, with the provider ids Jellyfin stored for it.

    An empty ``provider_ids`` is the server saying it could not resolve the
    title at all - which is what an arc, a part or a film in a tv library looks
    like to its search - and is therefore the only reliable way to find the
    tiles that will have no artwork. ``has_image`` is the other half: a season
    can be resolved and still show nothing, so the server's own ``ImageTags``
    is what decides whether a tile is blank, never the presence of an id.
    """

    item_id: str
    name: str
    kind: str
    path: str
    provider_ids: tuple[str, ...]
    has_image: bool = True
    series_id: str = ""
    index_number: int | None = None
    tmdb_id: str = ""


def normalise_location(path: str) -> str:
    """One spelling per library location: backslashes, no trailing separator.

    Deliberately *not* :func:`mediaforge.fsutil.normalise`: that calls
    ``os.path.abspath``, which rewrites a Windows path into something else when
    read on a POSIX host (and a test must be able to assert on the string
    Jellyfin sent). Case is kept for display; :func:`location_key` folds it.
    """
    return str(path).strip().replace("/", "\\").rstrip("\\")


def location_key(path: str) -> str:
    """The comparison form of a location: case-insensitive, separator-neutral."""
    return normalise_location(path).lower()


def parse_virtual_folders(payload: bytes | str) -> list[LibraryRef]:
    """``/Library/VirtualFolders`` -> one ref per library, locations normalised."""
    entries = json.loads(payload or b"[]")
    found: list[LibraryRef] = []
    for entry in entries:
        item_id = entry.get("ItemId") or entry.get("Id") or ""
        raw_locations = entry.get("Locations") or []
        found.append(
            LibraryRef(
                name=str(entry.get("Name", "")),
                item_id=str(item_id),
                collection_type=str(entry.get("CollectionType", "") or ""),
                locations=tuple(
                    normalise_location(location)
                    for location in raw_locations
                    if str(location).strip()
                ),
            )
        )
    return found


def parse_items(payload: bytes | str) -> list[ItemRef]:
    """``/Items`` -> the items that name a path; a virtual item has nothing to check."""
    return _items(json.loads(payload or b"{}"))


def parse_library_items(payload: bytes | str) -> list[LibraryItem]:
    """``/Items`` with ``Fields=ProviderIds`` -> the same items plus their ids."""
    return _library_items(json.loads(payload or b"{}"))


def _library_items(body: dict) -> list[LibraryItem]:
    found: list[LibraryItem] = []
    for entry in body.get("Items") or []:
        path = str(entry.get("Path") or "").strip()
        if not path:
            continue
        index = entry.get("IndexNumber")
        found.append(
            LibraryItem(
                item_id=str(entry.get("Id") or ""),
                name=str(entry.get("Name") or ""),
                kind=str(entry.get("Type") or ""),
                path=path,
                provider_ids=tuple(
                    sorted(str(key) for key in (entry.get("ProviderIds") or {}))
                ),
                has_image=bool((entry.get("ImageTags") or {}).get("Primary")),
                series_id=str(entry.get("SeriesId") or ""),
                index_number=index if isinstance(index, int) else None,
                tmdb_id=str((entry.get("ProviderIds") or {}).get("Tmdb") or ""),
            )
        )
    return found


def _items(body: dict) -> list[ItemRef]:
    found: list[ItemRef] = []
    for entry in body.get("Items") or []:
        path = str(entry.get("Path") or "").strip()
        if not path:
            continue
        found.append(
            ItemRef(
                item_id=str(entry.get("Id") or ""),
                name=str(entry.get("Name") or ""),
                kind=str(entry.get("Type") or ""),
                path=path,
            )
        )
    return found


class HttpJellyfinClient:
    def __init__(self, base_url: str, api_key: str = "", timeout_s: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        self.timeout_s = timeout_s

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def _request(self, path: str, *, method: str = "GET", auth: bool = True) -> bytes:
        body = b"" if method != "GET" else None
        request = urllib.request.Request(
            self.base_url + path, method=method, data=body
        )
        request.add_header("Accept", "application/json")
        if auth:
            if not self.api_key:
                raise JellyfinError("MF_JELLYFIN_API_KEY is empty")
            # 12.4 rejects `X-Emby-Token` with a 401; this scheme is what both
            # 12.x and 10.x accept.
            request.add_header("Authorization", f'MediaBrowser Token="{self.api_key}"')
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raise JellyfinError(f"{method} {path} -> HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise JellyfinError(f"{method} {path} -> {exc}") from exc

    def available(self) -> bool:
        try:
            payload = self._request("/System/Info/Public", auth=False)
        except JellyfinError:
            return False
        return b"Version" in payload or b"version" in payload

    def libraries(self) -> list[LibraryRef]:
        payload = self._request("/Library/VirtualFolders")
        return parse_virtual_folders(payload)

    def item_paths(self, library_id: str, *, page_size: int = 500) -> list[ItemRef]:
        """Every item under one library that names a path, whatever its type.

        Read-only and paged by ``StartIndex``: the largest measured library (781
        items) costs two requests, and a page that comes back empty ends the
        walk, so a server that caps ``Limit`` below what was asked cannot loop it.
        """
        found: list[ItemRef] = []
        start = 0
        while True:
            query = (
                f"?ParentId={library_id}&Recursive=true&Fields=Path"
                f"&EnableImages=false&EnableUserData=false"
                f"&Limit={page_size}&StartIndex={start}"
            )
            body = json.loads(self._request(f"/Items{query}") or b"{}")
            batch = _items(body)
            if not batch:
                return found
            found.extend(batch)
            start += len(batch)
            if start >= int(body.get("TotalRecordCount") or 0):
                return found

    def library_items(
        self, library_id: str, *, kinds: str = "Series,Movie", page_size: int = 500
    ) -> list[LibraryItem]:
        """Every Series/Movie/Season under one library, with what the server stored.

        ``item_paths`` deliberately asks for paths only; the poster command needs
        to know which titles the server failed to resolve and which tiles have no
        image at all, so it pages the same way and parses the richer payload. Two
        fields must be asked for by name: a payload without ``Fields=Path``
        carries no path at all (every item then looks virtual), and one with
        ``EnableImages=false`` carries no ``ImageTags`` (every tile then looks
        blank) - both measured 2026-12-09.
        """
        found: list[LibraryItem] = []
        start = 0
        while True:
            query = (
                f"?ParentId={library_id}&Recursive=true&IncludeItemTypes={kinds}"
                f"&Fields=Path,ProviderIds,ImageTags,SeriesId,IndexNumber"
                f"&EnableImages=true&EnableUserData=false"
                f"&Limit={page_size}&StartIndex={start}"
            )
            body = json.loads(self._request(f"/Items{query}") or b"{}")
            batch = _library_items(body)
            if not batch:
                return found
            found.extend(batch)
            start += len(batch)
            if start >= int(body.get("TotalRecordCount") or 0):
                return found

    def refresh(self, library: str | None = None) -> bool:
        if library:
            query = (
                "?metadataRefreshMode=Default&imageRefreshMode=Default"
                "&replaceAllMetadata=false&recursive=true"
            )
            self._request(f"/Items/{library}/Refresh{query}", method="POST")
        else:
            self._request("/Library/Refresh", method="POST")
        return True

    def internal_metadata_path(self) -> Path | None:
        """Where the server keeps its own metadata, as the server itself says.

        ``/System/Info`` answers a ``ProgramDataPath`` and an
        ``InternalMetadataPath`` (``<program data>/metadata``), and the per-item
        image folders live under ``<that>/library``. Asking rather than guessing
        keeps the path right wherever Jellyfin is installed. ``None`` when the
        server does not state one.
        """
        try:
            info = json.loads(self._request("/System/Info") or b"{}")
        except (JellyfinError, ValueError):
            return None
        if not isinstance(info, dict):
            return None
        stated = str(info.get("InternalMetadataPath") or "").strip()
        return Path(stated) if stated else None

    def wait_idle(self, timeout_s: float) -> bool:
        """True when no library scan is still running. Never raises."""
        deadline = timeout_s
        interval = 2.0
        waited = 0.0
        while waited < deadline:
            try:
                tasks = json.loads(self._request("/ScheduledTasks") or b"[]")
            except JellyfinError:
                return False
            busy = [
                task
                for task in tasks
                if str(task.get("State", "Idle")) != "Idle"
                and "scan" in str(task.get("Key", "")).lower()
                + str(task.get("Name", "")).lower()
            ]
            if not busy:
                return True
            sleep(interval)
            waited += interval
        return False


def sleep(seconds: float) -> None:
    import time

    time.sleep(seconds)

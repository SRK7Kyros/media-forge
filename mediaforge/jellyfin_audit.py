"""The two questions only Jellyfin can answer about its own libraries.

Every other check in this tool reasons about the clone tree and the database, so
both of these facts are invisible to it:

* **Is every location of our libraries the clone folder?** media-forge writes
  one folder per library and nothing else, so the one-way sync invariant ("the
  clone tree *is* the library") holds only while Jellyfin's own location list
  names that folder alone. A second location is a tree this tool never writes
  and never prunes - measured 2026-11-28: the Shows library kept
  ``D:\\Shows\\raiplay`` after the folder was deleted, and nine items survived a
  completed full scan because Jellyfin skips a location whose path is gone.
* **Does every path Jellyfin lists still resolve?** A dangling link, a foreign
  location and a tree deleted without a rescan all look the same from here: an
  item whose path is not on disk. Jellyfin 12.4's item DTO carries no missing
  flag, so this pass is the only place the question can be asked.

Both passes are report-only: they never delete anything and never ask Jellyfin
to scan or refresh, because deciding to clean a library is a human's call.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from .config import Settings
from .jellyfin import ItemRef, LibraryRef, location_key, normalise_location


@dataclass(frozen=True, slots=True)
class ForeignLocation:
    """A declared location that is not the clone folder, or no declaration at all."""

    library: str
    expected: str
    actual: str


@dataclass(frozen=True, slots=True)
class GhostItem:
    """Something Jellyfin lists whose path no longer resolves."""

    library: str
    item_id: str
    name: str
    kind: str
    path: str


def clone_location(settings: Settings, library: str) -> str:
    return normalise_location(str(settings.library_path(library)))


def is_clone_location(settings: Settings, library: str, location: str) -> bool:
    return location_key(location) == location_key(clone_location(settings, library))


def foreign_locations(
    settings: Settings,
    libraries: Sequence[LibraryRef],
    mapping: Mapping[str, str],
) -> list[ForeignLocation]:
    """Every location of a managed library that is not its clone folder.

    A library that declares no location at all is reported too: the invariant
    is "Jellyfin's location list names the clone folder", and an empty list
    cannot be shown to name anything.

    Unmanaged libraries are not judged - a Music library somewhere else is not
    this tool's business.
    """
    by_id = {ref.item_id: ref for ref in libraries}
    found: list[ForeignLocation] = []
    for library, item_id in mapping.items():
        ref = by_id.get(item_id)
        if ref is None:
            continue
        expected = clone_location(settings, library)
        if not ref.locations:
            found.append(ForeignLocation(library, expected, ""))
            continue
        found.extend(
            ForeignLocation(library, expected, location)
            for location in ref.locations
            if not is_clone_location(settings, library, location)
        )
    return sorted(found, key=lambda entry: (entry.library, entry.actual))


def dangling_items(
    items_by_library: Mapping[str, Sequence[ItemRef]],
    *,
    exists: Callable[[str], bool] = os.path.exists,
) -> list[GhostItem]:
    """The listed items whose path does not resolve, across every library.

    ``exists`` is injected so the report can be tested without a filesystem;
    the default follows links, so a dangling symbolic link reads as missing.
    """
    found = [
        GhostItem(library, item.item_id, item.name, item.kind, item.path)
        for library, items in items_by_library.items()
        for item in items
        if item.path and not exists(item.path)
    ]
    return sorted(found, key=lambda entry: (entry.library, entry.path))


def describe_foreign(entry: ForeignLocation) -> str:
    if not entry.actual:
        return (
            f"{entry.library}: Jellyfin reports no location, so it cannot be shown "
            f"to be only the clone folder {entry.expected}"
        )
    return (
        f"{entry.library}: Jellyfin also reads {entry.actual}, which is not the clone "
        f"folder {entry.expected} - items under it are outside the one-way sync, so "
        f"media-forge will never maintain or prune them"
    )


def describe_ghost(entry: GhostItem) -> str:
    kind = entry.kind.lower() or "item"
    return (
        f"{entry.library}: {kind} {entry.path} does not resolve ({entry.name}, "
        f"id {entry.item_id})"
    )

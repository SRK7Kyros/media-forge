"""The reviewed list of refusals ``anime-layout`` accepts, and the review of a run.

An identity pipeline that refuses is not broken; one that refuses *silently* is.  A
refusal is a claim ("this folder cannot be placed, and here is why"), and a claim that
is understood belongs in one reviewed file so `--check` can tell it apart from a new
one:

- a refusal the list names, with the same reason, is **expected**: it keeps being
  printed on every run, and it does not fail the check;
- a refusal the list does not name, or names with a different reason, is a **problem**:
  the pipeline changed under the reviewer's feet, and nothing may hide it;
- a listed refusal that no longer happens is **stale**: the list must describe the
  run, so the line is removed in the same change that resolves it.

Nothing here can turn a refusal into a success.  The entry never places a folder, and
`plugins/anime_derived.json` never learns about it.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .anime_layout import Row


class ExpectationsError(ValueError):
    """The reviewed list is not readable, or states two things about one folder."""


@dataclass(frozen=True, slots=True)
class Expected:
    """One reviewed refusal: the folder, and the claim that must still be true."""

    folder: str
    reason: str


@dataclass(frozen=True, slots=True)
class Review:
    """What a run's refusals say about the reviewed list."""

    expected: tuple[Expected, ...] = ()
    unmatched: tuple[Row, ...] = ()
    changed: tuple[tuple[Expected, Row], ...] = ()
    stale: tuple[Expected, ...] = ()

    @property
    def problems(self) -> tuple[str, ...]:
        """Every way the review disagrees with the run, in the order it is printed."""
        return (
            *(
                f"unexpected refusal {row.folder!r}: {reason_of(row)}"
                for row in self.unmatched
            ),
            *(
                f"{entry.folder!r} still refuses, but for another reason: {reason_of(row)} "
                f"(the list says {entry.reason!r})"
                for entry, row in self.changed
            ),
            *(
                f"stale expectation {entry.folder!r}: it no longer refuses, so remove "
                f"the line"
                for entry in self.stale
            ),
        )


def reason_of(row: Row) -> str:
    """The stable claim a refusal makes; ``detail`` carries the run's evidence."""
    return row.reason or row.detail


def load(path: Path) -> tuple[Expected, ...]:
    """Read the reviewed list.  A missing file reviews nothing, which refuses all."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ()
    except OSError as exc:
        raise ExpectationsError(f"{path}: {exc}") from exc
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise ExpectationsError(f"{path}: not JSON ({exc})") from exc
    if not isinstance(document, dict):
        raise ExpectationsError(f"{path}: expected an object")
    unknown = sorted(set(document) - {"$meta", "expected"})
    if unknown:
        raise ExpectationsError(f"{path}: unknown key(s) {', '.join(unknown)}")
    listed = document.get("expected", [])
    if not isinstance(listed, list):
        raise ExpectationsError(f"{path}: 'expected' must be a list")
    entries: list[Expected] = []
    seen: dict[str, str] = {}
    for spot, item in enumerate(listed, start=1):
        entry = _entry(item, path, spot)
        if entry.folder in seen:
            raise ExpectationsError(f"{path}: {entry.folder!r} is listed twice")
        seen[entry.folder] = entry.reason
        entries.append(entry)
    return tuple(entries)


def _entry(item: Any, path: Path, spot: int) -> Expected:
    if not isinstance(item, dict):
        raise ExpectationsError(f"{path}: entry {spot} is not an object")
    unknown = sorted(set(item) - {"folder", "reason"})
    if unknown:
        raise ExpectationsError(f"{path}: entry {spot} has unknown key(s) {', '.join(unknown)}")
    folder, reason = item.get("folder"), item.get("reason")
    if not isinstance(folder, str) or not folder.strip():
        raise ExpectationsError(f"{path}: entry {spot} states no folder")
    if not isinstance(reason, str) or not reason.strip():
        raise ExpectationsError(f"{path}: {folder!r} states no reason")
    return Expected(folder.strip(), reason.strip())


def review(refusals: Sequence[Row], expected: Sequence[Expected]) -> Review:
    """Match the run's refusals against the reviewed list, without ever hiding one."""
    listed = {entry.folder: entry for entry in expected}
    matched: list[Expected] = []
    unmatched: list[Row] = []
    changed: list[tuple[Expected, Row]] = []
    for row in refusals:
        entry = listed.get(row.folder)
        if entry is None:
            unmatched.append(row)
        elif entry.reason != reason_of(row):
            changed.append((entry, row))
        else:
            matched.append(entry)
    refused = {row.folder for row in refusals}
    stale = tuple(entry for entry in expected if entry.folder not in refused)
    return Review(tuple(matched), tuple(unmatched), tuple(changed), stale)


__all__ = [
    "ExpectationsError",
    "Expected",
    "Review",
    "load",
    "reason_of",
    "review",
]

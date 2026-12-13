"""Which source roots changed since the database last recorded them.

The daemon's first tick used to be a full pass, because a restart cannot know
what moved while it was down. It can: every reconcile records the root's ``stat``
signature, so comparing that record with one walk taken now answers the same
question without planning, writing, or asking Jellyfin to rescan anything.

This module is the comparison only, and it writes nothing - no lock, no journal,
no link. :mod:`mediaforge.daemon` spawns it as ``mediaforge drift`` so the
supervisor keeps opening no database of its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .config import Settings
from .scan import ScanError, Scanner

if TYPE_CHECKING:
    from .state import SqliteStateStore

CHANGED = "changed"
UNCHANGED = "unchanged"
UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class RootDrift:
    """One root's answer, and why it could not answer when it could not."""

    root_id: str
    state: str
    reason: str = ""


def measure(
    settings: Settings,
    store: SqliteStateStore | None,
    *,
    scanner: Scanner | None = None,
) -> tuple[RootDrift, ...]:
    """Compare every configured root with the signature the database holds.

    ``store=None`` means there is no state database yet, which is the same
    answer as a root with no recorded signature: ``unknown``, never ``changed``.
    A caller must not turn that into "nothing happened" - an unrecorded root is a
    reason to reconcile, not evidence that the tree is unchanged.
    """
    walker = scanner or Scanner(settings.exclude_globs)
    rows: list[RootDrift] = []
    for source in settings.sources:
        recorded = None if store is None else store.last_signature(source.root_id)
        if recorded is None:
            rows.append(RootDrift(source.root_id, UNKNOWN, "no signature recorded yet"))
            continue
        try:
            current = walker.enumerate_root(source).signature
        except ScanError as exc:
            rows.append(RootDrift(source.root_id, UNKNOWN, f"scan failed: {_first_line(exc)}"))
            continue
        state = UNCHANGED if current == recorded else CHANGED
        rows.append(RootDrift(source.root_id, state))
    return tuple(rows)


def as_states(rows: tuple[RootDrift, ...]) -> dict[str, str]:
    return {row.root_id: row.state for row in rows}


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return text.splitlines()[0] if text else exc.__class__.__name__


__all__ = ["CHANGED", "UNCHANGED", "UNKNOWN", "RootDrift", "as_states", "measure"]

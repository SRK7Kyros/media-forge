"""Removing a clone entry a re-placement left behind, once its row moved.

A title that folds into its mother re-plans every one of its files onto a new
target. When that plan is applied with ``--only`` - the write set is one title -
the entries the fold displaced sit outside it: their rows moved to the mother's
tile while the old links stayed where they were. No row names them any more, and
the source is still there at exactly that path, so neither ``plan`` nor a full
``sync`` ever shows them again; ``verify`` reports them as orphans and Jellyfin
keeps the part tile they make.

The proof is the link's own target plus the row that moved:

* the entry must be a symbolic link (a real file is never this tool's to delete);
* its target must be a path the ledger tracks (an untracked link is not);
* the row must name a *different* target (the row's own entry stays);
* that new target must exist (a missing one would make the entry the only link
  left, so it is kept until the ledger points somewhere real).

Only then is the entry removed, with the episode NFO beside it, and the title or
season folder it hollowed out goes through :func:`prune_empty_library_dirs`.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import fsutil
from .config import Settings
from .models import Op
from .reconciler import prune_empty_library_dirs
from .state import LinkRecord, SqliteStateStore

logger = logging.getLogger("mediaforge.fold")


@dataclass(slots=True)
class FoldResult:
    removed: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    libraries: set[str] = field(default_factory=set)

    @property
    def changed(self) -> bool:
        return bool(self.removed)


class FoldCompletion:
    """One walk of the clone tree, removing only what a moved row proves stale."""

    def __init__(
        self,
        settings: Settings,
        store: SqliteStateStore,
        *,
        dry_run: bool = False,
        wall=time.time,
    ) -> None:
        self.settings = settings
        self.store = store
        self.dry_run = dry_run
        self._wall = wall
        self._run_id: int | None = None

    def run(self) -> FoldResult:
        result = FoldResult()
        rows = {
            fsutil.normalise(row.source_path): row for row in self.store.iter_links()
        }
        for library in sorted(self.settings.library_dirs):
            base = self.settings.clone_root / self.settings.library_dirs[library]
            if not base.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [
                    name
                    for name in dirnames
                    if not fsutil.is_reparse_point(Path(dirpath) / name)
                ]
                for name in filenames:
                    self._inspect(Path(dirpath) / name, library, rows, result)
        if self._run_id is not None:
            self.store.finish_run(
                self._run_id,
                {"pruned": len(result.removed), "errors": len(result.errors)},
                "partial" if result.errors else "ok",
                int(self._wall()),
            )
        if result.removed and not self.dry_run:
            prune_empty_library_dirs(self.settings, result.libraries)
        return result

    def _inspect(
        self,
        path: Path,
        library: str,
        rows: dict[str, LinkRecord],
        result: FoldResult,
    ) -> None:
        if not fsutil.is_symlink(path):
            return
        target = fsutil.link_target(path)
        if target is None:
            return
        row = rows.get(fsutil.normalise(target))
        if row is None:
            return
        if fsutil.normalise(row.target_path) == fsutil.normalise(path):
            return
        if not fsutil.exists(row.target_path):
            result.kept.append(
                f"{path}: its source is tracked at {row.target_path}, which is missing"
            )
            return
        if self.dry_run:
            result.removed.append(fsutil.normalise(path))
            result.libraries.add(library)
            return
        if not self._remove(path, library):
            result.errors.append(f"{path}: could not be removed")
            return
        self._journal(path, target, library)
        result.removed.append(fsutil.normalise(path))
        result.libraries.add(library)

    def _remove(self, path: Path, library: str) -> bool:
        """Unlink one displaced entry and the NFO written beside it."""
        if not fsutil.is_within(path, self.settings.clone_root):
            return False
        try:
            os.unlink(str(path))
        except FileNotFoundError:
            pass
        except OSError:
            return False
        companion = path.with_suffix(".nfo")
        if fsutil.is_within(companion, self.settings.clone_root) and fsutil.exists(companion):
            try:
                os.unlink(str(companion))
            except OSError:
                logger.warning("%s: left in place, its entry is gone", companion)
        self.store.mark_dirty(library, int(self._wall()))
        return True

    def _journal(self, path: Path, target: Path, library: str) -> None:
        now = int(self._wall())
        if self._run_id is None:
            self._run_id = self.store.begin_run("fold-completion", now)
        op = Op(
            "FILE_PRUNE",
            fsutil.normalise(path),
            str(target),
            (("reason", "source tracked at another target"), ("library", library)),
        )
        self.store.log_attempt(self._run_id, op, "ok", "pruned", now)

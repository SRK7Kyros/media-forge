"""Removing clone entries whose source has disappeared, on their own clock.

A symbolic link is not a reference that keeps bytes alive: the moment the source
is deleted the space is already free. What remains is a dangling link, which
Jellyfin reports as an error, so the entry is removed here rather than waiting
for the reconciler's next settled scan.

Two passes answer the same question from both sides:

* the **row pass** runs every liveness tick and asks each row whether its source
  still exists;
* the **tree pass** runs on a slower clock and walks the clone tree, so a
  dangling link is removed even when the row that would have explained it is
  gone - a restored database, a run killed between link and row, a row deleted
  by hand. Without it, "the source disappeared" only heals while the database
  remembers it.

The row pass is one ``exists`` per row and stays cheap (measured 0.4 s and
29 575 file operations for 5 915 rows - five per row). The tree pass is the
expensive one - 16 566 entries on the clone here, and
on a 5400-rpm disk the cost of walking them cold is what made a sweep take
minutes - so it does not run on the liveness clock at all:

* its schedule lives in the database (``orphan_scan_next_ts``), not in this
  object, so every ``sweep`` child a daemon spawns does not start by walking the
  whole tree the way a per-process clock made it do;
* it stops after ``MF_ORPHAN_SCAN_BUDGET_ENTRIES`` links and remembers where it
  stopped, so one tick can never hold the disk for longer than one chunk;
* it also wakes early when the journal shows a run that began after the last
  completed walk and never finished - the one shape that leaves a link with no
  row to explain it;
* an entry a row still names is the row pass's decision, so the grace window that
  absorbs a downloader's delete-and-recreate stays with it, and an entry with no
  row at all is removed the first time a walk sees it.

Pruning is suspended for any source root whose path is not readable right now:
an unplugged drive reads exactly like "every file was deleted", and that
difference must never be guessed in the destructive direction.

This is deliberately not a second planner. It answers one question - "is this
still real?" - and it only ever removes an entry it can prove it created.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import fsops, fsutil
from .config import Settings, SourceRoot
from .linker import Linker
from .models import Op
from .reconciler import FOLDER_FILES, prune_empty_library_dirs
from .scan import probe_title_dirs
from .state import LinkRecord, SqliteStateStore

logger = logging.getLogger("mediaforge.liveness")

FOLDER_NFOS = ("movie.nfo", "tvshow.nfo", "season.nfo")

#: When the tree pass is next due, and when it last finished a whole walk. Both
#: are wall-clock seconds in ``state_meta``: a monotonic clock means nothing
#: across the process boundary between two ``sweep`` children.
ORPHAN_SCAN_NEXT = "orphan_scan_next_ts"
ORPHAN_SCAN_DONE = "orphan_scan_done_ts"

#: Where a walk that stopped on its budget left off, so the next one continues
#: instead of starting over. Empty means "at the beginning".
ORPHAN_SCAN_CURSOR = "orphan_scan_cursor"

#: The same, for the liveness pass: the last source path it judged, so the next
#: tick resumes after it instead of re-asking rows it already answered.
ROW_SCAN_CURSOR = "row_scan_cursor"


def _parent_of(row: LinkRecord) -> str:
    """The source folder one row lives in: the unit a single directory read answers."""
    return os.path.dirname(row.source_path) or row.source_path


@dataclass(slots=True)
class SweepResult:
    pruned: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    libraries: set[str] = field(default_factory=set)
    paused_roots: set[str] = field(default_factory=set)
    tree_walked: bool = False
    tree_links: int = 0
    tree_continues: bool = False
    #: File operations the walk actually issued, when the platform can count
    #: them, and the wall time it held the disk for. ``ops_by_library`` is the
    #: same count split the way an operator reads it: one library at a time.
    tree_ops: int | None = None
    tree_ops_by_library: dict[str, int] = field(default_factory=dict)
    tree_seconds: float = 0.0
    #: The liveness pass: source folders read, rows judged, and the file
    #: operations and wall time it cost. A folder read answers every row in it,
    #: so the folder count - not the row count - is what the disk was charged.
    row_folders: int = 0
    row_entries: int = 0
    row_continues: bool = False
    row_ops: int | None = None
    row_seconds: float = 0.0

    @property
    def changed(self) -> bool:
        return bool(self.pruned)


class LivenessSweeper:
    """Prunes a clone entry once its source has been gone for the grace window.

    The grace window is what keeps a delete-and-recreate (a downloader replacing
    a file) from flapping the mirror: the source must be missing on more than one
    observation before the entry is removed.
    """

    def __init__(
        self,
        settings: Settings,
        store: SqliteStateStore,
        linker: Linker,
        *,
        dry_run: bool = False,
        clock=time.monotonic,
        wall=time.time,
        sleeper=time.sleep,
        op_counter=fsops.file_operations,
    ) -> None:
        self.settings = settings
        self.store = store
        self.linker = linker
        self.dry_run = dry_run
        self._clock = clock
        self._wall = wall
        self._sleep = sleeper
        self._ops = op_counter
        self._missing_since: dict[str, float] = {}
        self._next_tree: float | None = None
        self._run_id: int | None = None
        self._kept_cache: dict[str, tuple[Path, ...]] = {}

    def sweep(
        self,
        *,
        grace_s: float | None = None,
        force_tree: bool = False,
        force_rows: bool = False,
    ) -> SweepResult:
        """One pass. ``grace_s`` overrides the configured flap window.

        A one-shot caller (the ``sweep`` verb, ``sync --full``) has no earlier
        observation to compare against, so it either waits the window itself or
        passes ``grace_s=0`` after having waited; the daemon does the latter.
        ``force_*`` is a person asking for the repair now, not a timer asking
        whether it is due.
        """
        result = SweepResult()
        now = self._clock()
        grace = self.settings.liveness_grace_s if grace_s is None else max(0.0, grace_s)
        self._run_id = None
        self._kept_cache = {}
        available = self._available_roots(result)
        sources = {source.root_id: source for source in self.settings.sources}
        self._row_sweep(available, sources, result, grace, now, force=force_rows)

        walked = self._tree_sweep(available, result, force=force_tree)

        if self._run_id is not None:
            self.store.finish_run(
                self._run_id,
                {"pruned": len(result.pruned), "errors": len(result.errors)},
                "partial" if result.errors else "ok",
                int(self._wall()),
            )
        # A chunked walk has not seen the whole tree yet, so only a completed one
        # may run the folder pass - otherwise every 30 s tick walked the library
        # a second time.
        healed = result.tree_walked and not result.tree_continues
        if (result.pruned or healed) and not self.dry_run:
            libraries = result.libraries | walked
            self._prune_folder_nfos(libraries)
            prune_empty_library_dirs(self.settings, libraries)
        return result

    def _row_sweep(
        self,
        available: Mapping[str, bool],
        sources: Mapping[str, SourceRoot],
        result: SweepResult,
        grace: float,
        now: float,
        *,
        force: bool = False,
    ) -> None:
        """Judge a chunk of the tracked rows, one folder read at a time.

        Asking "does this file still exist" per row is a seek per row: 5 915
        rows here is 29 575 file operations every 30 s, which on a 5400-rpm disk
        is 5 915 head movements and the one thing at boot that holds the drive.
        One directory read answers every row that lives in it, so the pass reads
        folders - 160 of them for the same rows, 1 950 operations - and judges a
        declared number of entries per tick, in ``source_path`` order, so its cost
        follows the budget and not the size of the library.
        """
        started = self._clock()
        ops_before = self._ops()
        # Rows a previous chunk found missing are re-asked first: the grace window
        # they are waiting out is the only reason to look at them twice, and a
        # one-shot sweep's second pass must see the rows its first pass flagged.
        for key in list(self._missing_since):
            row = self.store.get_link(key)
            if row is None or not available.get(row.root_id, True):
                self._missing_since.pop(key, None)
                continue
            self._judge(row, fsutil.exists(row.source_path), sources, result, grace, now)

        cursor = "" if force else str(self.store.get_meta(ROW_SCAN_CURSOR) or "")
        # A person typing `sweep` asked for the repair, not for a timer's share of
        # the disk: that run reads every row and starts from the beginning.
        budget = 0 if force else self.settings.liveness_budget_entries
        page = self.store.links_by_source(after=cursor or None, limit=budget or None)
        max_seconds = 0.0 if force else self.settings.liveness_max_seconds
        deadline = started + max_seconds if max_seconds > 0 else None
        rate = self.settings.liveness_entries_per_second
        pace = 1.0 / rate if rate > 0 else 0.0
        # Keyed by folder and read in first-seen order, so a source tree that
        # nests a title one level deeper still costs one read per folder.
        by_folder: dict[str, list[LinkRecord]] = {}
        for row in page:
            by_folder.setdefault(_parent_of(row), []).append(row)

        seen: set[str] = set()
        read = 0
        judged = 0
        consumed = ""
        for parent, batch in by_folder.items():
            if deadline is not None and judged > 0 and self._clock() >= deadline:
                break
            judged += len(batch)
            if pace > 0:
                wait = started + judged * pace - self._clock()
                if wait > 0:
                    self._sleep(wait)
            names = self._folder_names(parent)
            read += 1
            for row in batch:
                consumed = max(consumed, row.source_path)
                seen.add(fsutil.normalise(row.source_path))
                if not available.get(row.root_id, True):
                    self._missing_since.pop(fsutil.normalise(row.source_path), None)
                    continue
                self._judge(
                    row,
                    self._listed(row.source_path, names),
                    sources,
                    result,
                    grace,
                    now,
                )

        # The pass stopped early if the page itself was cut short, or if it left
        # part of its own page unjudged - the deadline is the only thing that can
        # do the second.
        stopped = bool(page) and consumed != page[-1].source_path
        continues = stopped or (budget > 0 and len(page) >= budget)
        result.row_folders = read
        result.row_entries = judged
        result.row_continues = continues
        result.row_seconds = self._clock() - started
        ops_after = self._ops()
        if ops_before is not None and ops_after is not None:
            result.row_ops = ops_after - ops_before
        if continues:
            self._remember(ROW_SCAN_CURSOR, consumed)
            return
        self._remember(ROW_SCAN_CURSOR, "")
        # Only a pass that covered every row may forget a key: a chunk boundary is
        # not evidence that a row went away, and forgetting one would restart its
        # grace clock.
        for key in [key for key in self._missing_since if key not in seen]:
            del self._missing_since[key]

    def _folder_names(self, folder: str) -> set[str] | None:
        """Every name in one source folder, from a single directory open.

        ``None`` when the folder cannot be read at all - a title on a volume that
        is away, a permission, a transient error. Every row under it is then
        asked directly, the way the pass always did, so an unreadable title is
        still not an empty one.
        """
        try:
            with os.scandir(folder) as entries:
                return {entry.name for entry in entries}
        except OSError:
            return None

    def _listed(self, path: str, names: set[str] | None) -> bool:
        """Whether the folder's own read names this row; else ask the file itself.

        A listed name is a present source without touching the file, and a name
        the folder does not list goes through ``lexists`` anyway - the authority,
        and the only thing that sees a case-different name on Windows.
        """
        if names is not None and os.path.basename(path) in names:
            return True
        return fsutil.exists(path)

    def _judge(
        self,
        row: LinkRecord,
        present: bool,
        sources: Mapping[str, SourceRoot],
        result: SweepResult,
        grace: float,
        now: float,
    ) -> None:
        key = fsutil.normalise(row.source_path)
        if present:
            self._missing_since.pop(key, None)
            return
        if any(
            fsutil.is_within(row.source_path, prefix)
            for prefix in self._kept_prefixes(
                row.root_id, sources.get(row.root_id), result
            )
        ):
            self._missing_since.pop(key, None)
            return
        first_seen = self._missing_since.setdefault(key, now)
        if now - first_seen < grace:
            return
        self._prune(row, result)
        self._missing_since.pop(key, None)

    @property
    def pending(self) -> int:
        """Entries seen missing but still inside the grace window."""
        return len(self._missing_since)

    def _available_roots(self, result: SweepResult) -> dict[str, bool]:
        """Whether each source root can be read right now.

        ``os.path.isdir`` on the root - not on a file inside it - is the whole
        guard: a drive letter that is not ready, a renamed folder or a dropped
        share makes every source path read as missing at once, and acting on
        that reading would empty the clone tree and the media server with it.
        """
        available: dict[str, bool] = {}
        for source in self.settings.sources:
            present = fsutil.is_dir(source.path)
            available[source.root_id] = present
            if not present:
                result.paused_roots.add(source.root_id)
        return available

    def _kept_prefixes(
        self, root_id: str, source: SourceRoot | None, result: SweepResult
    ) -> tuple[Path, ...]:
        """Where the rows of a title that cannot be enumerated right now live.

        A per-row "does this file exist" answers no for every file of a title on
        a sleeping volume, exactly as it does for a deleted file, so the title
        has to be probed as a whole before a single row is judged. The answer is
        cached per sweep: only a missing row asks.
        """
        if root_id in self._kept_cache:
            return self._kept_cache[root_id]
        prefixes: list[Path] = []
        if source is not None and fsutil.is_dir(source.path):
            for probe in probe_title_dirs(source.path, self.settings.exclude_globs):
                if probe.walkable:
                    continue
                prefixes.extend((probe.logical, probe.target))
                message = (
                    f"{source.root_id}/{probe.relpath} cannot be read at {probe.target} "
                    f"({probe.error})"
                )
                if message not in result.kept:
                    result.kept.append(message)
                    logger.warning("%s; keeping every tracked entry under it", message)
        kept = tuple(prefixes)
        self._kept_cache[root_id] = kept
        return kept

    def _tree_sweep(
        self,
        available: Mapping[str, bool],
        result: SweepResult,
        *,
        force: bool = False,
    ) -> set[str]:
        """Walk the clone tree for dangling links no database row explains.

        A row explains every entry this tool writes, so this pass only heals the
        shapes the rows cannot: a link whose run died before recording it, or a
        database restored from a copy older than the tree. That is why it keeps
        its own, much slower schedule and stops on a budget instead of walking
        16 000 entries on every liveness tick of a 5400-rpm disk.

        An entry with no row gets no grace window: the window exists to absorb a
        downloader replacing a file it already mirrored, which is a row's shape.
        A rowless link is either stale or will be re-planned by the next sync,
        and a grace here would have to outlive the ``sweep`` child that saw it.
        """
        if not self._tree_due(force):
            return set()
        wall = self._wall()
        # Counted, not a path: a walk that stops after N links must resume after
        # the same N, whatever the tree's own order happens to be.
        skip = int(self.store.get_meta(ORPHAN_SCAN_CURSOR) or 0)
        budget = self.settings.orphan_scan_budget_entries
        # Booked before the walk, not after: a walk that is killed half way must
        # not come back on the next tick as if nothing had happened.
        self._schedule(wall + self.settings.orphan_scan_interval_s)
        roots = [
            source.path
            for source in self.settings.sources
            if available.get(source.root_id, True)
        ]
        # A title on another volume is a link target outside its source root;
        # its own real path is what the clone link names, so it has to be one of
        # the roots this pass recognises as "this tool's entry". Probing every
        # source title is tens of thousands of file operations, so it happens
        # only when a rowless link's target is outside the source roots - the one
        # shape that cannot be decided without it. A pass with nothing dangling
        # (the normal case) pays none of it.
        title_targets: list[Path] | None = None
        # An entry a row still names is the row pass's decision, and that pass
        # owns the grace window a downloader's delete-and-recreate needs. Without
        # this, the tree walk would unlink a file the moment its source blinked,
        # in the same sweep that the row pass was still waiting out.
        tracked = {
            fsutil.normalise(row.target_path) for row in self.store.iter_links()
        }
        # A title on another volume is a link target outside its source root;
        # its own real path is what the clone link names, so it has to be one of
        # the roots this pass recognises as "this tool's entry". Only a title
        # that is readable right now is added: an offline one must not make its
        # dangling links prunable.
        walked: set[str] = set()
        position = 0
        examined = 0
        continues = False
        started = self._clock()
        max_seconds = self.settings.orphan_scan_max_seconds
        deadline = started + max_seconds if max_seconds > 0 else None
        rate = self.settings.orphan_scan_links_per_second
        pace = 1.0 / rate if rate > 0 else 0.0
        for library in sorted(self.settings.library_dirs):
            base = self.settings.clone_root / self.settings.library_dirs[library]
            if not base.is_dir():
                continue
            walked.add(library)
            ops_before = self._ops()
            for path in self._clone_links(base):
                if position < skip:
                    position += 1
                    continue
                if budget > 0 and examined >= budget:
                    continues = True
                    break
                if deadline is not None and examined > 0 and self._clock() >= deadline:
                    continues = True
                    break
                position += 1
                examined += 1
                if pace > 0:
                    # The walk's own op rate: each link costs a directory query
                    # already paid plus one QueryInformation, and the budget is
                    # about operations per second on a disk somebody else is
                    # writing to, not about bytes.
                    due = started + examined * pace
                    wait = due - self._clock()
                    if wait > 0:
                        self._sleep(wait)
                if fsutil.normalise(path) in tracked or os.path.exists(str(path)):
                    continue
                target = fsutil.link_target(path)
                if target is None:
                    continue
                if not any(fsutil.is_within(target, root) for root in roots):
                    if title_targets is None:
                        title_targets = self._title_targets(available)
                    if not any(fsutil.is_within(target, root) for root in title_targets):
                        continue
                self._prune_orphan(path, library, target, result)
            ops_after = self._ops()
            if ops_before is not None and ops_after is not None:
                result.tree_ops_by_library[library] = ops_after - ops_before
            if continues:
                break

        result.tree_walked = True
        result.tree_links = examined
        result.tree_continues = continues
        result.tree_seconds = self._clock() - started
        if result.tree_ops_by_library:
            result.tree_ops = sum(result.tree_ops_by_library.values())
        if continues:
            self._remember(ORPHAN_SCAN_CURSOR, position)
            # Immediately due: the next sweep continues from here, so a bounded
            # walk still covers the tree in a few ticks instead of a few days.
            self._schedule(wall)
            return walked
        self._remember(ORPHAN_SCAN_CURSOR, "")
        self._remember(ORPHAN_SCAN_DONE, wall)
        self._schedule(wall + self.settings.orphan_scan_interval_s)
        return walked

    def _remember(self, key: str, value: float | str) -> None:
        """Record the tree pass's own bookkeeping - never during a dry run."""
        if not self.dry_run:
            self.store.set_meta(key, str(value))

    def _schedule(self, next_ts: float) -> None:
        """When the tree pass is due next: in this run now, on disk unless dry."""
        self._next_tree = next_ts
        if not self.dry_run:
            self.store.set_meta(ORPHAN_SCAN_NEXT, str(next_ts))

    def _tree_due(self, force: bool) -> bool:
        """Whether the tree pass may walk now.

        Three witnesses, and no fourth: the schedule, a run that died after the
        last completed walk, or a caller that forced it. Everything else - a
        deleted file, a replaced one, a folder that went away - arrives as a row
        whose source no longer exists, and the row pass already answers that.
        """
        if force:
            return True
        interval = self.settings.orphan_scan_interval_s
        if interval <= 0:
            return False
        next_ts = self._next_tree
        if next_ts is None:
            next_ts = float(self.store.get_meta(ORPHAN_SCAN_NEXT) or 0.0)
        if self._wall() >= next_ts:
            return True
        done = float(self.store.get_meta(ORPHAN_SCAN_DONE) or 0.0)
        return self.store.unfinished_runs_since(int(done)) > 0

    def _title_targets(self, available: Mapping[str, bool]) -> list[Path]:
        """Real paths of title-level links on another volume.

        A clone link into such a title names the volume that holds the bytes, so
        that path has to count as one of this tool's own. Walking every source
        title costs tens of thousands of file operations, which is why this is
        asked only when a rowless link's target is outside every source root.
        """
        targets: list[Path] = []
        for source in self.settings.sources:
            if not available.get(source.root_id, True):
                continue
            targets.extend(
                probe.target
                for probe in probe_title_dirs(source.path, self.settings.exclude_globs)
                if probe.walkable
                and fsutil.normalise(probe.target) != fsutil.normalise(probe.logical)
            )
        return targets

    def _clone_links(self, base: Path) -> Iterator[Path]:
        """Every link under ``base`` in the same order on every run.

        ``os.walk`` returns names, so asking whether each of the ten thousand
        files Jellyfin owns is a link costs one ``lstat`` each; a ``scandir``
        entry already carries that answer from the directory read. Sorted names
        are what lets a budgeted walk resume: the same tree yields the same
        sequence, so "skip the first N" names the same entry next time.
        """
        stack = [base]
        while stack:
            directory = stack.pop()
            try:
                with os.scandir(directory) as listing:
                    entries = sorted(listing, key=lambda entry: entry.name)
            except OSError:
                continue
            below: list[Path] = []
            for entry in entries:
                try:
                    if entry.is_symlink():
                        yield Path(entry.path)
                        continue
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                # Never walk through a link in the clone tree: the entries beyond
                # it are not this tool's, and unlinking them would be a delete
                # outside the tree it writes.
                if not fsutil.is_reparse_point(Path(entry.path)):
                    below.append(Path(entry.path))
            stack.extend(reversed(below))

    def _prune_orphan(
        self, path: Path, library: str, target: Path, result: SweepResult
    ) -> None:
        """Remove a dangling link that no row accounts for.

        The proof of provenance is the link's own target: nothing but this tool
        writes symbolic links into the clone tree, and a target under a
        configured source root names exactly the kind of entry it creates.
        """
        if not self.dry_run and not self._unlink(path):
            result.errors.append(f"{path}: could not be removed")
            return
        if not self.dry_run:
            self.store.mark_dirty(library, int(self._wall()))
            self._journal_orphan(path, target, library)
        result.pruned.append(fsutil.normalise(path))
        result.libraries.add(library)

    def _prune_folder_nfos(self, libraries: set[str]) -> None:
        """Remove folder NFOs from a title folder that emptied out.

        An episode row owns the episode NFO, never the folder NFO, so the last
        episode of a deleted series leaves its ``tvshow.nfo`` behind and Jellyfin
        keeps advertising a show with no files. Only folders with no media of
        their own and no surviving child are touched; a season folder left with
        nothing but its ``season.nfo`` loses that file the same way.
        """
        if not libraries:
            return
        for library in sorted(libraries):
            root = self.settings.clone_root / self.settings.library_dirs[library]
            if not root.is_dir():
                continue
            keeps: set[str] = set()
            folders: list[tuple[str, list[str], list[str]]] = []
            for dirpath, dirnames, filenames in os.walk(root, topdown=True):
                dirnames[:] = [
                    name
                    for name in dirnames
                    if not fsutil.is_reparse_point(Path(dirpath) / name)
                ]
                folders.append((dirpath, list(dirnames), list(filenames)))
            for dirpath, dirnames, filenames in reversed(folders):
                # Anything this tool did not write keeps the folder alive.
                leftovers = any(name not in FOLDER_FILES for name in filenames)
                has_kept_child = any(
                    fsutil.normalise(Path(dirpath) / name) in keeps for name in dirnames
                )
                if leftovers or has_kept_child:
                    keeps.add(fsutil.normalise(dirpath))
                    continue
                for name in FOLDER_FILES:
                    candidate = Path(dirpath) / name
                    if fsutil.exists(candidate):
                        self._unlink(candidate)

    def _prune(self, row: LinkRecord, result: SweepResult) -> None:
        target = Path(row.target_path)
        if not self._inside_clone(target):
            result.errors.append(
                f"{target}: outside the clone root {self.settings.clone_root}; "
                "liveness removes only entries it made inside that tree"
            )
            return
        if fsutil.exists(target):
            if not self._owns(row, target):
                result.errors.append(
                    f"{target} is no longer this tool's link for {row.source_path}; "
                    "not pruning it"
                )
                return
            if not self.dry_run and not self._unlink(target):
                result.errors.append(f"{target}: could not be removed")
                return

        if row.nfo_path and fsutil.exists(row.nfo_path) and not self.dry_run:
            self._unlink(Path(row.nfo_path))

        if not self.dry_run:
            self.store.delete_link(row.source_path)
            self.store.mark_dirty(row.library, int(self._wall()))
            self._journal(row, target)
        result.pruned.append(fsutil.normalise(target))
        result.libraries.add(row.library)

    def _owns(self, row: LinkRecord, target: Path) -> bool:
        return fsutil.entry_owned_by(target, row.source_path, row.target_ino)

    def _inside_clone(self, path: Path) -> bool:
        return fsutil.is_within(path, self.settings.clone_root)

    def _unlink(self, path: Path) -> bool:
        """Delete one clone entry, and refuse anything outside the clone root.

        Provenance in this file is "this tool created the entry", and that claim
        is only true inside the tree it writes. A row naming a path elsewhere (a
        restored database, a clone root that moved, a hand-edited row) is not
        evidence of ownership, so it is reported rather than acted on.
        """
        if not self._inside_clone(path):
            return False
        try:
            os.unlink(str(path))
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return True

    def _journal(self, row: LinkRecord, target: Path) -> None:
        now = int(self._wall())
        if self._run_id is None:
            self._run_id = self.store.begin_run("liveness", now)
        op = Op(
            "FILE_PRUNE",
            fsutil.normalise(target),
            row.source_path,
            (("reason", "source gone"), ("library", row.library)),
        )
        self.store.log_attempt(self._run_id, op, "ok", "pruned", now)

    def _journal_orphan(self, target: Path, source: Path, library: str) -> None:
        now = int(self._wall())
        if self._run_id is None:
            self._run_id = self.store.begin_run("liveness", now)
        op = Op(
            "FILE_PRUNE",
            fsutil.normalise(target),
            str(source),
            (("reason", "source gone (no row)"), ("library", library)),
        )
        self.store.log_attempt(self._run_id, op, "ok", "pruned", now)

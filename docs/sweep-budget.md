# What the clone-tree sweep costs, and in what unit

The sweep exists so a dangling link the database cannot explain is still removed.
On a 5400-rpm disk the question "is this cheap enough to run on a timer" is not
answered by bytes: a sequential read of a whole film is a handful of operations,
while a walk over every entry of the clone is tens of thousands of directory
reads, and it is the operation rate that keeps the heads moving (measured
2026-12-13: 4.49 GB sequential read added nothing to the kernel pool, 90 s of
idle churn added +56 MB at ~39 000 small file operations per second). So the pass
declares its budget in file operations and wall time, and reports what it did.

## The budget

| key | default | meaning |
|---|---|---|
| `MF_ORPHAN_SCAN_INTERVAL_SECONDS` | 21600 | how often a completed walk is due again (`0` disables the pass) |
| `MF_ORPHAN_SCAN_BUDGET_ENTRIES` | 2000 | links one pass may examine (`0` = no limit) |
| `MF_ORPHAN_SCAN_MAX_SECONDS` | 60 | wall time one pass may hold the disk (`0` = no cap) |
| `MF_ORPHAN_SCAN_LINKS_PER_SECOND` | 200 | the pass's declared op rate, in links/s (`0` = as fast as the disk allows) |

A pass that stops on any of them records an integer cursor
(`orphan_scan_cursor`) and sets the next tick due immediately, so a full walk is
covered by a few bounded ticks rather than one long one. A second `sweep` that
meets a writer already holding the state lock exits 4 instead of queueing: two
passes over one clone is what the schedule exists to prevent.

Each link costs at most a `readlink` plus an `lstat` (5 and 5 file operations
measured with `GetProcessIoCounters`), so 200 links/s is at most ~2 000
operations per second, against the ~39 000/s an idle Windows box generates by
itself.

## Measured on this host (2026-12-13, `D:\Media\Jellyfin`, 5400-rpm WD30EFRX)

| pass | entries | file operations | wall | rate |
|---|---|---|---|---|
| whole tree walk, unbounded | 5 915 links / 16 566 entries | 4 356 (`anime` 2 078, `movies` 1 238, `shows` 1 040) | 0.09 s | 46 838 ops/s (warm) |
| tree walk at the shipped budget | 2 000 links | 882 | 10.0 s | 88 ops/s |
| row pass (every 30 s) | 5 915 rows | 29 575 (5 per row) | 0.4 s | — |
| process total, shipped budget incl. row pass | — | 32 269 | 10.4 s | 3 111 ops/s |

The walk is cheap in operations because `os.scandir` serves each entry's type
from the directory read (`WIN32_FIND_DATA`); `os.walk` plus one `islink` per file
was 16 566 separate lookups before the rewrite. What made the old timer
expensive was therefore frequency, not one pass: a `sweep` child every 30 s, each
walking the whole tree, held the disk continuously.

Probing every source title (`probe_title_dirs`, to recognise a title linked in
from another volume) cost another ~34 000 operations per pass. It now runs only
when a rowless link's target falls outside every source root - the one case that
cannot be decided without it - so a pass with nothing dangling pays none of it.

## Under load

A synthetic writer on the same disk (`D:\_mf-io-load`, 4 KiB create+write+delete,
916 files/s) sustained 2 748 file operations per second while the tree walk ran.
The shipped-budget pass took 10.0 s warm under that load, the same as idle,
because the pace, not the disk, sets its duration; 0.09 s unbounded. The loader
and the walk did not slow each other measurably with NTFS metadata warm.

**Caveat, not closed:** those numbers are warm. Cold metadata on the HDD is what
makes a pass slow (5 915 row `lstat`s is 5 915 seeks ≈ 74 s at ~80 IOPS if none
are cached), and the startup delay plus this budget bound how much of it one
process may absorb before stopping, but the cold case was not measured - dropping
the Windows file cache needs a reboot or admin tooling and was out of scope.

## How to re-measure

`GetProcessIoCounters` (via `mediaforge.fsops.file_operations`, which returns
`None` off Windows) read either side of each phase; the tree pass reports
`tree_ops`, `tree_ops_by_library`, `tree_seconds` and `ops_per_second` in
`mediaforge sweep --json` and in its printed summary. A dry run measures without
writing the schedule (`mediaforge sweep --dry-run --json`).

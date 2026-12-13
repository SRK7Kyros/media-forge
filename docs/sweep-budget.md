# What a sweep costs, and in what unit

The sweep exists so a dangling link the database cannot explain is still removed.
On a 5400-rpm disk the question "is this cheap enough to run on a timer" is not
answered by bytes: a sequential read of a whole film is a handful of operations,
while a walk over every entry of the clone is tens of thousands of directory
reads, and it is the operation rate that keeps the heads moving (measured
2026-12-13: 4.49 GB sequential read added nothing to the kernel pool, 90 s of
idle churn added +56 MB at ~39 000 small file operations per second). So each
pass declares its budget in file operations and wall time, and reports what it did.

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

## The liveness pass, and why it is measured in folders

The 30 s pass answers a different question - "does this row's source still
exist" - and it used to ask it one row at a time: 5 915 `lexists` calls, 5 per
row, 29 575 file operations every 30 s. That is a *seek per row* on a cold disk.

One directory read answers every row that lives in it. `os.scandir` on a title
folder returns the names it holds, so a row whose basename is listed is present
without the file being touched at all; a name the folder does not list goes
through `lexists` anyway, which keeps the semantics identical to the old pass,
including a case-different name on Windows. A folder that cannot be read at all
(`OSError`) answers `None` and every row under it is asked directly, so an
unreadable title is still not an empty one.

| key | default | meaning |
|---|---|---|
| `MF_LIVENESS_BUDGET_ENTRIES` | 15000 | rows one pass may judge (`0` = no limit); 500/s x 30 s, so one cycle fits one tick and a bigger library continues on the next |
| `MF_LIVENESS_MAX_SECONDS` | 30 | wall time one pass may hold the disk (`0` = no cap) |
| `MF_LIVENESS_ENTRIES_PER_SECOND` | 500 | the pass's declared judge rate (`0` = as fast as the disk allows) |

Rows are read in `source_path` order - the primary key, so an ordered index scan
with no sort and a cursor that is a name rather than an offset - and a pass that
stops records `row_scan_cursor`. Rows a chunk found missing are re-asked first on
the next pass, because the grace window they are waiting out is the only reason
to look at them twice; a chunk boundary may not forget a pending row, because it
is not evidence the row went away. `mediaforge sweep` typed by a person ignores
all three limits: a person asked for the repair, a timer asked for a share.

The row pass was the operation source all along, not the tree walk: 1 950
operations against 29 575 for the same answer, 15x fewer, and 160 folder reads
instead of 5 915 file stats. At the shipped rate that is 11.8 s and 164
operations per second; the cold case is measured as far as Windows allows below.

## Measured on this host (2026-12-13, `D:\Media\Jellyfin`, 5400-rpm WD30EFRX)

| pass | entries | file operations | wall | rate |
|---|---|---|---|---|
| whole tree walk, unbounded | 5 915 links / 16 566 entries | 4 356 (`anime` 2 078, `movies` 1 238, `shows` 1 040) | 0.09 s | 46 838 ops/s (warm) |
| tree walk at the shipped budget | 2 000 links | 882 | 10.0 s | 88 ops/s |
| row pass at the shipped budget (the 30 s child) | 5 915 rows in 160 folders | 1 942 | 11.8 s | 164 ops/s |
| one child with both passes due | 2 000 links + 5 915 rows | 2 824 | 24.3 s | 116 ops/s |

Both numbers come from `mediaforge sweep --dry-run --json`, which reports each
pass's own count in its `rows` and `tree` block. The walk is cheap in operations
because `os.scandir` serves each entry's type from the directory read
(`WIN32_FIND_DATA`); `os.walk` plus one `islink` per file was 16 566 separate
lookups before the rewrite. What made the old timer expensive was therefore
frequency and the per-row pass together, not one tree walk: a `sweep` child every
30 s, each walking the whole tree and asking about every row, held the disk
continuously.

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

## Cold: what could be measured, and what is arithmetic

The file cache *can* be dropped on this host without touching anything else:
enable `SeProfileSingleProcessPrivilege` on the token and call
`NtSetSystemInformation(SystemMemoryListInformation, MemoryPurgeStandbyList)`
(`0` = done; `0xC0000061` = the privilege is not held). Two traps: the privilege
is present-but-disabled, so `AdjustTokenPrivileges` must be called at all, and
`TOKEN_PRIVILEGES` must be marshalled with `Pack = 4` - `LUID` is 4-byte aligned,
so a naive struct puts it at offset 8 and the call answers
`ERROR_NOT_ALL_ASSIGNED` (1300) while still returning true. `MemoryEmptyWorkingSets`
(`1`) trims every process's working set, the system cache included, and is the
heavier option.

Measured after a purge, whole pass over 5 915 rows in 160 folders:

| shape | file operations | wall, warm | wall, after purge |
|---|---|---|---|
| one `lexists` per row | 29 575 | 0.14 s | 0.14 s (not cold - see below) |
| one directory read per folder | 1 950 | 0.17 s | 1.0-2.0 s |

**Directory reads do come off the platters**: the folder pass went 0.17 s to
1.0-2.0 s, and to 6-33 s when `MemoryEmptyWorkingSets` ran first (the whole
machine then re-faults its pages and the pass queues behind them, so those
numbers are an upper bound, not the disk's own cost). **File metadata does not
go cold**: the same 29 575 `lexists` still took 0.14 s after the purge, because
NTFS keeps MFT records and dentries in the file-system driver, and no documented
call drops them short of a reboot or a volume dismount. So the per-row shape's
cold cost is *arithmetic on a measured number* rather than a measurement.

That number, measured with `FILE_FLAG_NO_BUFFERING` random 4 KiB reads on this
volume (300 reads across 12 files, cache bypassed, so every read is a head
movement): **11.2 ms p50, 21.2 ms mean, 40.7 ms p90**. One head movement per
distinct file is the floor for the old shape and one per folder for this one:

| shape | cold head movements | at p50 | at mean |
|---|---|---|---|
| one `lexists` per row | 5 915 | 66 s | 125 s |
| one directory read per folder | 160 | 1.8 s | 3.4 s |

**Why the pass cannot become the 1 000 ops/s problem whatever the disk does.**
The operations per cycle are 1 950 no matter how long each takes; the declared
rate sets the wall time (11.8 s), the wall-time cap stops a pass at 30 s, and
the entry budget and cursor let a larger library finish over a few ticks. So the
operation rate is bounded by the rate, and the disk's own slowness only shows up
as a longer tick - which is the thing the cap exists for.

## Detection latency

The interval is a safety net, not the detector. A delete event schedules a sweep
one grace window later (`--grace 0`, because the window already passed), and the
daemon's idle tick covers the event the OS never delivered. For this library
(5 915 rows against a 15 000-row budget) either one judges every row in a single
pass, so a real delete is pruned on the event's clock exactly as before; what
changed is that the pass now costs 1 950 operations instead of 29 575. A library
above the budget needs `ceil(rows / rate / interval)` ticks per cycle, which is
the trade the cursor makes explicit and `MF_LIVENESS_BUDGET_ENTRIES` is the knob
for.

## How to re-measure

`GetProcessIoCounters` (via `mediaforge.fsops.file_operations`, which returns
`None` off Windows) read either side of each phase; each pass reports its own
`ops`, `seconds` and `ops_per_second` in `mediaforge sweep --json` (the `rows`
and `tree` blocks) and in the printed summary. A dry run measures without
writing the schedule (`mediaforge sweep --dry-run --json`).

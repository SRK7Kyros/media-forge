# media-forge

Maintains a **Jellyfin-shaped clone tree** next to the media library you
already have, so Jellyfin can be pointed at a clean `Movies/ Shows/ Anime/` tree
without a byte being copied, renamed or moved in the originals.

```
D:\Shows\streaming-community\MCU 1.1 - Iron Man (2008)\...1080p.mkv
D:\Shows\animeunity\One Piece (ITA) (1999)\One Piece (ITA) (1999) - 700.mp4
        -> symbolic link (zero bytes; deleting the source frees it at once)
        ▼
D:\Media\Jellyfin\
    Movies\Iron Man (2008)\Iron Man (2008).mkv + movie.nfo
    Anime\One Piece (1999)\Season 17\One Piece (1999) - S17E700.mp4 + tvshow.nfo
```

The library keeps the naming *you* chose; the clone gets the naming Jellyfin
insists on. Every clone entry is a symbolic link, so nothing is duplicated on
disk and deleting a source frees its bytes immediately - the dangling entry is
swept within seconds (`MF_LIVENESS_INTERVAL_SECONDS`), so the mirror only ever
shows what the sources still have.

## Requirements

- **Windows 10/11** (NTFS). The clone is built from symbolic links, and the
  pruning proof reads NTFS link targets and inodes.
- **Python 3.11+** and [uv](https://docs.astral.sh/uv/). One runtime dependency,
  [`watchdog`](https://pypi.org/project/watchdog/) — the OS event backend
  (`ReadDirectoryChangesW` on Windows, inotify/FSEvents/kqueue elsewhere). If it is
  ever missing the daemon polls instead, so the tree stays correct, just later.
- `SeCreateSymbolicLinkPrivilege` for the process that writes the clone tree:
  an elevated shell, Windows Developer Mode, or the scheduled task below.
  `mediaforge status` reports whether the current process has it.
- A media library laid out with a `Title (Year)` folder per movie and per show.
  Nothing is moved or renamed in it - that is the point.

A clone root on a different volume is fine in the default `symlink` mode;
`MF_LINK_MODE=hardlink` additionally requires one volume shared with every source.

## What it looks like

Real output from the machine this was written on (three libraries, one root per
source shape):

```text
$ mediaforge status
media-forge 0.1.0
clone root   D:\Media\Jellyfin
source       anime    D:\Shows\animeunity
source       shows    D:\Shows\streaming-community
links        symlink (sweep every 30s, grace 2s)
watch        events (settle 20s, poll 15s)
jellyfin     http://127.0.0.1:8096 (refresh on, key set)

library      movies  done 66
library      shows   done 551
library      anime   done 492

run #672  2026-11-20T14:03:11 daemon ok          no changes
run #671  2026-11-20T14:02:33 liveness ok        pruned 1

$ mediaforge plugins
root anime (D:\Shows\animeunity)
 * animeunity               0.85  90%+ of videos are .mp4; every sampled name is '<Folder> - <n>.mp4'
   streaming_community      0.20  most folders end with (YYYY)
   -> animeunity at 0.85 (floor 0.60)
root shows (D:\Shows\streaming-community)
 * streaming_community      1.00  95%+ of videos are .mkv; most folders end with (YYYY); JSON sidecar
   -> streaming_community at 1.00 (floor 0.60)

$ mediaforge verify
tracked 1109, healthy 1109, clone files scanned 1670
verdict: clean
```

`verify` is the honest one: it re-reads every link in the clone tree and asks the
database to vouch for it. `plan` is the same question asked before writing
anything, and `sync` prints the same rows after doing them.

`pruned 1` counts *files*, not operations: removing one episode plans four - its
link, its episode NFO, and the two folders whose emptiness is then re-checked -
and a folder that still holds episodes is simply left alone. A run that changes
nothing says `unchanged` and touches neither the disk nor the database.

## Commands

| command | what it does |
|---|---|
| `mediaforge init` | create the clone tree, state dir and a `.env` from `example.env` |
| `mediaforge plugins` | show every plugin and the score it gives each source root |
| `mediaforge plan` | print the entire diff — writes nothing |
| `mediaforge sync` | reconcile once (`--dry-run`, `--apply`, `--full` also sweeps, when the tree pass is due) |
| `mediaforge sweep` | remove dangling entries once (`--grace`, `--tree-due`, `--dry-run`) |
| `mediaforge daemon` | run sync/sweep on a clock, from filesystem events (`watch` is the old name) |
| `mediaforge drift` | which roots disagree with the signature the last reconcile recorded - the daemon's first-tick question, and it writes nothing |
| `mediaforge status` | state, libraries, last run |
| `mediaforge verify` | prove the clone tree matches the database |
| `mediaforge jellyfin-check` | print Jellyfin's library ids, every location of each, and any listed path that no longer resolves |
| `mediaforge posters` | write the art Jellyfin reads from the clone - `poster.jpg`, `backdrop.jpg`, `logo.png`, `landscape.jpg` per title, `poster.jpg` per season, `<video>-thumb.jpg` per episode - from a mirror of Jellyfin's own metadata first, TMDB only for what it lacks (`--dry-run`, `--refresh`, `--library`, `--only`, `--skip`, `--mirror`) |

Exit codes: `0` ok, `1` problems (see the reported rows), `2` config, `3`
Jellyfin unreachable, `4` another instance holds the lock.

### What `jellyfin-check` proves

The one-way sync holds only while Jellyfin's own location list names the clone
folder alone: media-forge writes `<clone root>/<library>/` and nothing else, so a
library with a second location holds items it will never maintain or prune and
the command exits `1`. Measured 2026-12-02: the Shows library also named a
`raiplay` folder under `D:\Shows`, deleted on 11-28, and nine items (six
episodes, one season, a series, the folder) survived the completed full scan of
12-01 because Jellyfin skips a location whose path does not exist. That location
was removed by hand later the same evening; nothing in this tool edits one.

The same command walks each managed library's items and lists the ones whose
`Path` no longer resolves - a dangling link, a foreign location and a tree
deleted without a rescan are indistinguishable from here, and 12.4's item DTO
carries no missing flag. `--no-ghosts` skips that walk, `--limit` caps the rows
printed; the list is an observation and does not change the exit code, so
skipping it can never turn a failing check into a passing one. Both passes are
report-only: they never delete anything and never ask Jellyfin to scan or refresh.

### What `posters` writes, and why it is the clone

Jellyfin searches TMDB with the folder's own name, so a folder that is an arc, a
part or a film in a tv library - `Attack on Titan - The Final Season`,
`Haikyu!! 4 Part 2`, `Jujutsu Kaisen 3 - The Culling Game Part 1` - matches no
series, stores no provider id, and has nothing to fetch an image from: the tile
is blank. Measured 2026-12-09 on this host: 15 of the 42 anime series carry an
empty `ProviderIds` for exactly that reason, and every one of them had a
`poster.jpg` beside it that a human had put there (2026-12-08 22:56), which is
why the library looked healthy and why a rebuild would have blanked them again.

**An image Jellyfin fetched lives in server state and dies with the item.** Every
image the server holds is a row in `BaseItemImageInfos` naming a file under its
own `metadata/library`, and deleting a library's items cascades both away -
measured 2026-12-10: the Anime library's 5 158 items went to **0** image rows
when its stale `CollectionFolder` was deleted to make it mixed, while the Movies
and Shows libraries, never rebuilt, kept 328 and 818. A file the clone holds is
served from the clone instead and is re-adopted by any later scan. That is the
whole reason this writes files and not metadata, and the names are the ones
Jellyfin's local provider reads (measured on 12.4, 2026-12-10):

| where | file | becomes |
|---|---|---|
| `<title>\` | `poster.jpg` | Primary |
| `<title>\` | `backdrop.jpg` | Backdrop |
| `<title>\` | `logo.png` | Logo |
| `<title>\` | `landscape.jpg` | Thumb |
| `Season NN\` | `poster.jpg` | the season's Primary |
| `Season NN\` | `<video stem>-thumb.jpg` | that episode's Primary |

The target set is the server's own item list - every Series and Movie tile, every
Season folder and every episode file under the libraries named - so a new episode
gets its thumbnail from the same sync that links it. A title's TMDB id is taken
from `plugins/anime_derived.json` (`entries[].tmdb` for a series, `films[]` for a
film) when media-forge already knows it, and only a folder absent from that
document falls back to the query ladder: the full folder name, each shorter
` - ` prefix, then those with a trailing number or
`arc`/`part`/`movie`/`final`/`series`/`season` dropped, scored on TMDB's own title
fields. A result has to cover at least half the query and either half its own
name or start with those words in order; a folder that already holds a file is
`kept`, and only `--refresh` rewrites one. A file TMDB has no art for is reported
`no-art` and nothing is written.

**The mirror is read first.** `MF_ART_MIRROR` names copies of Jellyfin's own
`metadata/library` tree (a volume shadow copy is one), keyed by the same
path-derived item id the re-created library uses: it holds the exact bytes the
tile used to show, costs no quota and cannot drift from what the library looked
like. Measured 2026-12-10 against shadow copy 5 (01:52) and the 5 223 current
anime item ids: **27/27** series tiles with poster, backdrop, landscape and logo;
**64/65** seasons; **4 662/5 126** episodes; **0/5** films (a film the mirror
never held, since the Anime library's five film tiles were created after the
snapshot). The server's **live** metadata tree is then read as the last root -
the path comes from `/System/Info` (`InternalMetadataPath`), never from a guess -
because an image the server fetched for an item lives there and nowhere else,
and leaving it there is exactly the server-side state this pass exists to
replace. TMDB is asked only for what is left, and it can supply the poster, the
backdrop and a logo; `landscape.jpg` is a 16:9 crop TMDB does not offer as an
asset, so it comes from a mirror or not at all. One detail of that tree decides
the lookup: it stores **every** item's Primary as `poster.jpg` whatever the kind,
so an episode is read under that name and written under the clone's
`<stem>-thumb.jpg`; asking the mirror for the clone's name finds nothing
(measured: the first run restored 166 files and reported 5 125 `no-art`, every
episode among them, before the mapping was added). The download asks
`image.tmdb.org` for `image/jpeg` (and `image/png` for a logo) on purpose: the
same URL answers WebP when the request advertises it (measured 2026-12-09: 240123
bytes JPEG against 179368 bytes RIFF), and a WebP payload under a `.jpg` name is
not something to hand to Jellyfin, so a non-matching answer is refused rather
than saved.

**Run against the real tree on 2026-12-10**, the pass wrote **4 856 image files**
into `D:\Media\Jellyfin\Anime`: 32 title posters, 32 backdrops, 32 logos, 32
landscapes, 65 season posters and 4 663 episode thumbnails. Of those, the shadow
copies supplied all but **15** (the five films' poster, backdrop and logo - no
snapshot holds them, since the film tiles are newer) and **1** season's poster
(Fairy Tail: 100 Years Quest's `Specials`, the only season folder the shadow
lacks), all from TMDB; and **6** came from the server's live tree, which is the
residual a first pass left behind: those five films' `landscape.jpg` and one
episode's poster (Yu-Gi-Oh! GX `S01E126`) existed only as server state, so their
`BaseItemImageInfos` row still named Jellyfin's own folder. The library then reads
them all: one image refresh produced **4 856** rows whose `Path` is the clone file
- 4 760 Primary (32 titles + 65 seasons + 4 663 episodes), 32 Backdrop, 32 Logo
and 32 Thumb - and **no** image row for any of the 5 223 anime items names a path
outside the clone. The API reports a Primary on 27/27 Series, 5/5 Movie, 65/65
Season and 4 663/5 126 Episode items. The 463 episodes left blank have no image
in the snapshot and no usable still on TMDB (measured earlier: none for this era,
and the four largest gaps have no derived record to map a TMDb season onto, so a
guess would be a wrong picture). A second run wrote nothing (`4 760 kept`,
`0 wrote`), `plan` still shows the same operations and **0 prunes**, and `verify`
stays at 5 915 of 5 917 with only the two pre-existing `Blade` rows.

A season's own art is a narrower problem (measured 2026-12-09: 18 of the 71 anime
`Season` items had no image, 0 of the Shows library's 52). It must be that
season's art, so the show is resolved first - the stored TMDB id when the parent
carries one, media-forge's document otherwise - and then one season of it is
chosen, in an order that refuses to guess: the season TMDB *names* after the
folder's distinctive words (`Mugen Train Arc` against `Entertainment District
Arc`, both 2021), else the number the folder claims (`Haikyu!! 4 Part 2` is
season 4), else the season that began in the folder's year. A show TMDB files as
a single season has no art for the folder that says 2, and a film has no seasons
at all: both are `no-art`, never the show's own poster under a season. 9 of those
18 were filled on 2026-12-09 and the other 9 stay blank for exactly that reason -
a wrong season's art is worse than a blank tile. Jellyfin reads
`Season NN/poster.jpg` like any folder image but only on an image refresh or
scan.

**It is part of a sync** (`MF_ART_ENABLED`, on by default) when
`MF_JELLYFIN_API_KEY` is set: the pass runs after the tree is written and before
the refresh request, so a new title reaches the library with its covers in the
same pass. The one thing it needs beyond the tree is the item *ids*, which only
the server has, and a mirror is keyed by exactly those. A second run writes
nothing - each name is kept if it is on disk, so the common case is one `stat`
per file. `mediaforge posters` is the same pass on its own, with `--dry-run`,
`--refresh`, `--library`, `--only`, `--skip titles|seasons|episodes` and
`--mirror DIR` (repeatable) and `--no-frames`. Nothing is ever written outside the clone library -
a title folder that is itself a link to another volume is refused, so the
physical tree stays as the downloader wrote it - and art never counts as content
when the planner decides a folder is empty, so a fully vacated tile still goes
away with its covers.

**Where no still exists, the episode supplies one** (`mediaforge/thumbs.py`,
`MF_ART_FRAME_FALLBACK`, `--no-frames` to leave such a tile blank for one run).
A still always wins: the mirror is asked first, TMDb next for the titles and
seasons it covers, and only an episode both answered nothing for is given one
ffmpeg frame at `FRAME_POSITION` - a tenth of the way into the episode - stepped
forward through `FRAME_RETRIES` (18/26/35/45/60/75 %) while the frame there is
black (`YAVG` < 24) or uniform (`YMAX - YMIN` < 12). A video that cannot be read,
holds no video stream, or gives no usable frame at any of the seven positions is
refused and the tile stays blank: a black tile is never written. The frame thumb
carries a JPEG `COM` marker, which is how the next run knows it may be replaced
by a still that has appeared since and why a real still is never overwritten.
Measured 2026-12-10 over the Anime library: **463** thumbs written (**14 899 160 B**,
mean 32 180 B, median **0.40 s** per frame), every one of the 4,663 thumbs that were
already there byte-identical, and a second pass writing **0**. `--progress` prints one
flushed line per target, which is what makes a long backfill watchable in a log.

## Configuration

Everything comes from `.env` in the checkout, overridden by the process
environment. `example.env` documents every key; the ones that matter first:

```ini
MF_CLONE_ROOT=D:\Media\Jellyfin
MF_SOURCE_SHOWS=D:\Shows\my-library
MF_SOURCE_ANIME=D:\Shows\my-anime
MF_JELLYFIN_API_KEY=            # empty = maintain the tree, never ask Jellyfin to rescan
```

- Sources are `MF_SOURCE_<ROOT_ID>`; any number of them exist, each is matched to a
plugin by content, not by name. `MF_PLUGIN_OVERRIDE_<ROOT_ID>=<plugin id>` pins one.
A library that nests titles by provider (`<library>/<provider>/<title>/`) needs **one
root per provider folder**: a plugin names the show from the first path component
under its root, so a root above the provider level would make the provider the show.
`MF_ANIME_SINGLE_SEASON` and `plugins/anime_seasons.json` control the anime season
layout (see *Anime season layout* below); `MF_SEASON_MAP` points the plugin at a
different map file when the shipped one is not yours to edit.

Symbolic links cross volumes freely, so the clone root may live on another
disk. `MF_LINK_MODE=hardlink` (the pre-2026-11-13 behaviour) still requires
the clone root to share a volume with every source, and the tool refuses to
start otherwise rather than silently falling back to a copy.

## Link mode and liveness

`MF_LINK_MODE` decides what a clone entry is:

- `symlink` (default) - a symbolic link. It holds no bytes, so deleting a source
  frees the space at once. What is left is a dangling link, which
  `LivenessSweeper` removes once the source has been missing for
  `MF_LIVENESS_GRACE_SECONDS`. A delete event schedules that sweep a grace window
  later, so a downloader's delete-and-recreate does not flap the mirror; the idle
  sweep runs every `MF_LIVENESS_INTERVAL_SECONDS` (default 30 s, `0` disables it)
  for anything the events missed. A series folder that empties out loses its
  `tvshow.nfo` and its directory in the same sweep. A second, slower pass walks
  the clone tree every `MF_ORPHAN_SCAN_INTERVAL_SECONDS` (default 6 h, `0`
  disables it) and removes dangling links no database row explains - a restored
  state database, a run killed between the link and its row - and clears a folder
  NFO left in a title folder that holds nothing else. That pass keeps its schedule
  in the database rather than in the process, so the 30 s children the daemon
  spawns do not walk the tree each; it stops after
  `MF_ORPHAN_SCAN_BUDGET_ENTRIES` links (default 2000, `0` = no limit), after
  `MF_ORPHAN_SCAN_MAX_SECONDS` (default 60, `0` = no cap) and at
  `MF_ORPHAN_SCAN_LINKS_PER_SECOND` (default 200, `0` = no pacing) and resumes
  from there on the next sweep, and it runs early only when the journal holds a run
  that began after the last completed walk and never finished. Those three are the
  pass's declared budget, in the unit a disk charges for: measured on the live
  clone, a whole 5 915-link walk over 16 566 entries is 4 356 file operations and
  0.09 s warm. The every-30 s row pass has the same three knobs
  (`MF_LIVENESS_BUDGET_ENTRIES`, `MF_LIVENESS_MAX_SECONDS`,
  `MF_LIVENESS_ENTRIES_PER_SECOND`, default 15000 / 30 / 500) and reads each
  source folder once instead of asking about every row: 1 950 file operations for
  5 915 rows, against 29 575 for one `lexists` per row, with `row_scan_cursor`
  resuming a pass that stops. Numbers and the cold measurement:
  `docs/sweep-budget.md`.
  A second sweep that meets one already running exits with the lock instead of
  queueing another pass. An entry a database
  row still names belongs to the first pass, which owns the grace window; one with
  no row at all is removed the first time a walk sees it. `mediaforge sweep` walks
  the tree now (`--tree-due` defers to the schedule instead), because a person
  typing the command is asking for the repair, not for a timer.
- `hardlink` - an NTFS hard link: same inode, no bytes copied either, but the
  data stays on disk until every name is gone. Same volume only.

Pruning is suspended for any source root whose path cannot be read when the
sweep runs: an unplugged drive, a renamed folder or a dropped share makes every
file under it read as deleted, and that reading must never be acted on. The
daemon log says `pruning paused for <root>` once, and `pruning resumed` when it
comes back; nothing under that root is removed in between.

Creating a symbolic link on Windows needs `SeCreateSymbolicLinkPrivilege`:
either an elevated process (the `MediaForge` task runs with RunLevel Highest) or
Windows Developer Mode. A Medium-integrity shell has neither - `mediaforge
status` reports the mode, and `validate()` warns when it cannot be honoured.
Switching an existing hard-link tree to `symlink` repoints each entry on the next
sync (`LINK_REPOINT`); a legacy hard link whose source is already gone is
reclaimed through its recorded inode rather than left behind.

## How it decides

1. **Scan** a root with `stat` only (never an `open`): file list, extension
   histogram, a structural sample, and a signature that changes when a file is
   added, removed, resized or touched.
2. **Detect** the plugin: every plugin in `plugins/` scores the sample; the
   highest wins if it clears `MF_PLUGIN_MIN_CONFIDENCE`, otherwise the root is
   refused — a guess would reorganise the wrong tree. When detection fails on a
   root that *used* to resolve (a finished cleanup, an unmounted drive), the
   plugin recorded in the database is reused so an emptied root can still prune.
3. **Plan** a diff between what the plugin wants, what the clone tree is, and
   what the database remembers. Each disagreement has exactly one operation:
   `MKDIR`, `LINK_CREATE`, `LINK_REPOINT`, `LINK_ADOPT`, `NFO_WRITE`,
   `NFO_DELETE`, `SKIP`, `FILE_PRUNE`, `DIR_PRUNE`.
4. **Reconcile**: directories, then links, then NFOs, then prunes. A row is
   committed *before* its syscall, so an interruption leaves a row without a
   file (recoverable) and never a file without a row (unprovable).

## When it runs

`sync` is the truth and `daemon` only decides *when* to run it. The two never share
a process: every action is a `mediaforge sync`/`sweep` child, so a plugin that dies
kills one child instead of the supervisor, and every log line names a command you
can run by hand.

1. **Events arm a root** (`watchdog`, the OS backend). A create, modify or move
   under a source means "look at this root soon" — never "this is what changed".
2. **The `stat` signature is the truth.** The reconcile that follows walks the root
   and diffs it against the database, whatever the events claimed.
3. **Settle and gap.** A root that keeps changing re-arms, so a file still being
   written is not reconciled mid-download (`MF_SETTLE_SECONDS`, default 20 s); two
   runs of one root are never closer than `MF_MIN_GAP_SECONDS` (30 s).
4. **Everything an event cannot answer degrades to a scan**: an overflowed queue, a
   root on a share that emits nothing (it is polled on `MF_POLL_INTERVAL_SECONDS`),
   a full pass every `MF_SCAN_FULL_INTERVAL_SECONDS` (6 h), and an idle sweep. An
   event's absence is never read as "nothing changed".
5. `MF_WATCH_MODE=poll` disables events everywhere (a debugger, an unsupported
   filesystem); `off` makes `daemon` refuse to start. A delete only *schedules* the
   sweep one grace window later - the event is not the pruning decision - and the
   idle sweep asks the child for the configured window instead, so a delete whose
   event never arrived is still pruned, just later.

Startup is a comparison, not a full pass. Every reconcile records the root's `stat`
signature, so the first tick asks `mediaforge drift` what disagrees with that record
and syncs only those roots; a tree that did not move while the daemon was down spawns
no child at all. The answer comes from a child because the supervisor opens no
database, and an answer it cannot get (no database yet, an unreadable root, a failed
probe) falls back to the full pass the old first tick ran unconditionally. The walk
happens after `MF_STARTUP_DELAY_SECONDS` (default 120 s, `0` off), so a boot does not
add a second scan on top of Jellyfin's and Defender's, and daemon children run
`BELOW_NORMAL_PRIORITY_CLASS` so a reconcile loses to whatever the user is doing.

**One arrival, one regeneration.** A settled root is one `sync --source` run, so a
title that drops three episodes at once is planned, linked, given its art and
refreshed once - measured in a scratch clone on 2026-12-10: three episodes of one
new title in one directory = 1 sync run, then silence; a new title plus a new
episode of an existing one in the same window = 1 run naming both titles. The run
is `--source`, not `--only`: a scoped `--only` still walks the whole root and skips
the library refresh, so it is not the daemon's primitive. Art and the Jellyfin
refresh follow only the libraries the run touched, and the refresh is debounced
(`MF_JELLYFIN_DEBOUNCE_SECONDS`), so a burst of events does not become a burst of
library scans.

## The service

The task is a launcher and the launcher is hidden:

```
MediaForge (Task Scheduler, as DESKTOP-1EHVJ82\Giulio, Highest, Hidden)
  wscript.exe service\launch-daemon-hidden.vbs      <- SW_HIDE at create time
    pwsh -File service\Start-MediaForge.ps1         <- supervisor, holds a mutex
      python -m mediaforge daemon                   <- the loop, owns no state
        python -m mediaforge sync|sweep             <- children, one per run
```

- **Triggers**: at startup, at logon, and a 1-minute repetition. The repetition is
  the only timer in the design and does no work of its own: while the supervisor is
  alive the task is `Running`, and `IgnoreNew` makes the trigger a no-op; when it is
  not, this relaunches the hidden wrapper. `RestartOnFailure` did **not** bring a
  killed supervisor back on this host (measured 2026-12-10), which is why the net is
  a trigger.
- **Two layers of one-instance**: the supervisor holds
  `Global\MediaForgeSupervisor-<hash of the checkout>`, and the daemon holds
  `Global\MediaForgeDaemon-<sha1(state dir)[:16]>`. A daemon started by hand exits
  **4** with "another daemon already holds ...". The daemon-name is keyed on the
  state directory on purpose: a scratch clone with its own state dir is allowed to
  run beside the real one.
- **The supervisor exports `MF_SUPERVISOR_PID`.** A daemon it started polls that pid
  every 5 s and stops when it is gone, finishing any run in flight first. Without it
  an orphan keeps the state mutex and every later restart answers exit 4 - measured:
  killing the supervisor's pwsh left a daemon that blocked the task until it was
  killed by hand.
- **The supervisor watches its launcher.** Task Scheduler's End stops the `wscript`
  and nothing further, so the supervisor polls its parent pid too and, when it is
  gone, kills the daemon and exits. `Stop-ScheduledTask MediaForge` therefore leaves
  no process behind (measured: 3 s) and the next start is clean.
- **Restart policies**: exit 4 waits 60 s (someone else is writing); a child that
  lived under a minute backs off 30/60/120/240/300 s; a run that lasted a minute
  restarts on the short clock. The loop never exits, so "it died" can never become
  "it stays dead".

## Anime season layout

Absolute-numbered anime (`One Piece … - 700.mp4`) lands in one flat
`Season 01` with `<displayorder>absolute</displayorder>`, so Jellyfin matches
episode 700 against TMDB's absolute list. Detection is a file-name shape, not a
root: `<show> - E001.mkv` in another root (a downloader's anime runs) follows the
same rules. A show listed in
`plugins/anime_seasons.json` instead gets **its provider's seasons**:

```json
{ "title": "One Piece", "year": 1999, "mode": "absolute",
  "seasons": [[1, 61, "Saga del Mare Orientale"], [2, 16, "…"], …] }
```

`seasons` is `[season, episode_count]` in ascending order, specials excluded, and
the counts are cumulative, so absolute 700 falls in the season that owns
693–748. `mode: absolute` keeps the provider's global episode number in the file
name (`S17E700`, which is how TMDB numbers One Piece inside season 17);
`mode: per_season` restarts at 1 (`S02E16`). An optional third element stores
the provider's season title (TMDB it-IT); without one the overview falls back
to `Stagione N`. The schema still accepts a title-less `[season, count]` pair.

The map is a **snapshot of a metadata provider**, not a live lookup: the pipeline
never reaches the network and a rerun must be deterministic. Add a show by
copying its season list from TMDB and recording `provider` plus `fetched` — the
schema rejects gaps, duplicates, season 0 and descending order. A show without
an entry keeps the flat layout; `MF_ANIME_SINGLE_SEASON=true` forces the flat
layout for every show.

`plugins/anime_seasons.json` is a generated artifact — do not edit it by hand.
`mediaforge anime-seasons` rebuilds it from the committed TMDB fixture
(`tests/fixtures/tmdb_one_piece.json`: `tv/37854` plus one it-IT payload per
season, trimmed to the season names and the absolute episode numbers); the
output is byte-identical or the command says what changed. `anime-seasons
--refresh` re-fetches the fixture from TMDB (needs `MF_TMDB_API_KEY` in `.env`,
honours `MF_OFFLINE`, records today as `fetched`) and is the only path that
touches the network. The tests pin the projection: the fixture's absolute
numbers must tile exactly 1–1180 and sum to the show's `number_of_episodes`,
the generator output must equal the committed bytes, and a live fetch must
project to the same tuples (skipped without a key or with `MF_OFFLINE`).

TMDB's 23-season split is fan-maintained, not arc-canonical: its own
episode-groups (e.g. Wikipedia Seasons) count Drum 15, Alabasta 38 and Zou 36
against 14, 39 and 55 here, and those groups are not the 23-season partition,
so the layout never follows them. TVDB splits the same run differently again,
and the other providers expose no season concept at all.

A provider may also publish one **entry per season** instead of one global
numbering: AnimeUnity splits `My Hero Academia` (2016) into `My Hero Academia 2`
(2017), `… 3` (2018) and so on, each numbering its episodes from 1, so the tree
holds one folder per season. A numbered folder whose base is a sibling is folded
onto that sibling — one folder, the suffix as the season, the file's own number
as the episode — and the family writes the same empty `tvshow.nfo`. The rule
refuses to guess: the base must be an unambiguous sibling, the suffix must be
2–30, the family must publish a `2` (a lone `Macross 7` or `Black Jack 21` is a
different series in the franchise, not season 7), the numbered folder must hold
two or more videos (`Gintama 2` is a film), and a season may not premiere before
its base. Measured over the whole catalogue on 2026-11-30 (6 290 entries): 367 of
374 such families qualify. The known miss is a numbered sequel the metadata
provider treats as its own show — `Gunbuster 2` is `Diebuster` — which lands as a
wrong season rather than as lost media.

Mapped shows write a `tvshow.nfo` that **asserts no display order** (Jellyfin's
default is TMDB's own seasons). That empty file matters: it displaces the
`absolute` an earlier run wrote, and a leftover `tvshow.nfo` is never pruned
while its folder still holds links.

A file may also hold a **run of episodes**: the downloader merges a provider arc
into one video and names the span (`Detective Conan (1996) - E0185-E0188
480p.mkv`, 27 such files and 72 labels on 2026-12-06). That file is ONE episode
covering those labels — it lands as `S01E185-E188` with
`<episodenumberend>188</episodenumberend>` in its episode `.nfo`, which Jellyfin
maps onto `IndexNumberEnd`. Both carriers are written for every run, because they
stop being interchangeable at four digits. Measured on 12.4.0 with two link-only
files and no `.nfo`: `S01E100-E101` became an episode `100`–`101` (the name alone
was read), while `S01E1000-E1002` became an episode `1000` with **no** end — every
multi-episode pattern in the path parser caps a label at three digits
(`Emby.Naming`, `(?<epnumber>[0-9]{1,3})…(?<endingepnumber>[0-9]{1,3})`). A show
that passes 999 — Conan reaches 1282 — can only state its end in the NFO. The
inner labels are not items of their own, and a run crossing a season boundary
(none does today) stops at its season's last episode, because one item cannot
span two seasons.

**An episode's name is derived, not its label.** An hour-long TMDB episode the
provider served as two 25-minute videos (Detective Conan's E11 at labels 11 and
12) makes every label after the split hold the previous episode, so a library that
names an item after its label shows the next episode's title on the first half.
`mediaforge/episode_titles.py` derives each episode's width in labels from its TMDB
`runtime` over the season's median (rounded, never more than six), takes the
provider's own label list from the scan, and advances TMDB's own `(1/2)`-style
marker for the second half (`(2/2)`; a doubled episode whose name carries no marker
is named `(1/2)`/`(2/2)` on both files). A file that holds every half takes the
plain title, and a file spanning two episodes takes the first one's (its
`episodenumberend` already states the rest). The walk must close at the provider's
last label; a title that does not close, has an episode without runtime, or whose
TMDB entry is not one ordinary season is **refused whole** and keeps the names it
had. The name travels in the episode's own `.nfo` as `<title>`, in the library's
language (`it-IT`, `en-US` only where TMDB leaves a placeholder), so any refresh of
the episode - the daemon's ordinary library refresh after a sync included - takes
it from the clone with the server's internet providers off. The layout does not
change. This runs inside every `sync` the daemon
makes, from `state/cache/tmdb-titles`, with no snapshot and no hand edit. Rule,
measurements and refusals: `docs/episode-titles.md`.

Every season folder of an absolute-numbered anime also gets a `season.nfo`
(root `<season>`, the season number plus a `<plot>`/`<overview>` pair stating
that season's *true* episode range from the snapshot counts, e.g. S3 `78–91`).
Both tags carry the same text because Jellyfin's NFO parser only reads `plot`:
an `overview`-only file is silently ignored and the provider prose wins. The range comes
from the counts on purpose: TMDB's prose overviews contradict its own counts on
One Piece S3/S13/S14/S15 (S3 prose says 78–92 for 14 episodes), and S3's prose
overlaps S4's (episode 92 is claimed twice), so no partition could satisfy the
prose. `season.nfo` is a first-class folder NFO: the prune path, liveness and
`verify` treat it like `tvshow.nfo`/`movie.nfo`.

Jellyfin keeps the display order **per series, not per folder**, so a series
first scanned under the flat layout — which is every show that has just gained
seasons this way — keeps `absolute` however often it rescans; clear it once with
`POST /Items/{id}` (`DisplayOrder: ""`, full DTO — see `AGENTS.md`). Season *names* ("Saga Di Dressrosa") are TMDb's `ImportSeasonName`
setting, not something this tool writes. One order per series is also why the
arc and the flat view cannot both exist in a single library: the seeded layout
gives arc seasons *and* absolute episode numbers (`S17E700`), and a second,
fully flat library over a second clone tree is the only way to also see one
continuous season.

## Safety invariants

- Nothing under a source root is ever written, renamed or deleted. `verify`
  checks the clone against the database; `plan` shows every intended change.
- A file at a target that the database does not claim is **refused**, not
  replaced: `refusing to replace` in the report.
- Pruning requires proof of provenance (`MF_PRUNE_REQUIRE_KNOWN_INODE`): a
  symbolic link must name its recorded source, and a hard link (including a
  legacy one from the hard-link era) must still carry the recorded inode. A
  file that was swapped out is skipped rather than deleted.
- `MF_DRY_RUN=true` makes every command read-only, including `daemon`.
- One writer at a time (a lock file in the state dir). The daemon holds no lock,
  so `plan` and `status` still answer while it is running; only a second writer
  gets exit 4.

## Layout

```
plugins/            one module per source shape (detect + plan)
mediaforge/                config, scan, registry, planner, reconciler, linker,
                    liveness, state, nfo, verify, watcher, events, daemon,
                    jellyfin client, cli
service/            Start-MediaForge.ps1, Install-MediaForgeTask.ps1,
                    Uninstall-MediaForgeTask.ps1, Install-JellyfinService.ps1,
                    Install-AdminTask.ps1, admin-run.ps1
tests/              pytest, including a real NTFS tree end to end
```

A plugin is a plain module exposing `id`, `name`, `version`, `priority`,
`default_library`, `detect(ctx) -> Detected | float` and
`plan(ctx) -> Iterable[PlannedItem]`. See `mediaforge/plugin_api.py`.

## Running it for real

```powershell
uv venv .venv --python 3.11
uv pip install --python .venv\Scripts\python.exe -e .[dev]
.venv\Scripts\python.exe -m mediaforge init
.venv\Scripts\python.exe -m mediaforge plugins   # each root must resolve
.venv\Scripts\python.exe -m mediaforge plan      # read this before writing anything
.venv\Scripts\python.exe -m mediaforge sync
.venv\Scripts\python.exe -m mediaforge verify
```

Boot persistence (runs as the interactive user, elevated, hidden, starts at boot):

```powershell
# elevated, once
.\service\Install-MediaForgeTask.ps1
Start-ScheduledTask -TaskName MediaForge
```

The script registers `MediaForge` as S4U by default. For `LogonType Password`, pass
the Windows password - Task Scheduler cannot copy a credential from an older task,
so it has to be supplied:

```powershell
$env:OC_ACCOUNT_PASSWORD = '<windows password>'; .\service\Install-MediaForgeTask.ps1
```

`service\launch-daemon-hidden.vbs` is the task's action: `shell.Run(..., 0, ...)` is
the only way to hide the window at create time on this host, because Windows
Terminal is the default terminal and adopts any console created visible.
`service\Start-MediaForge.ps1` supervises `mediaforge daemon` and appends every
start and exit to `logs\supervisor.log`.

**The supervisor holds the old code.** It starts one python child and that child
keeps the modules it imported, so a code change reaches the tree only when the task
is restarted: `Stop-ScheduledTask MediaForge`, wait a few seconds, then
`Start-ScheduledTask MediaForge`. The stop now takes the whole tree down by itself -
the supervisor watches its launcher and kills its daemon when the task's `wscript`
goes (measured: 3 s) - and `Get-CimInstance Win32_Process` should show no
`-m mediaforge` process in the gap.

**Do not pipe the child's stderr into a PowerShell pipeline while
`$ErrorActionPreference = 'Stop'`**: with `2>&1` each stderr line becomes an
ErrorRecord, the first one throws, the pipe closes and python dies — a silent
30-second crash loop that looks exactly like "the daemon keeps restarting"
(measured 2026-11-12). The supervisor redirects to files instead.

Registered as the user rather than SYSTEM on purpose: the state database lives in
`C:\ProgramData\media-forge`, whose `-wal`/`-shm` sidecars are created by whoever
writes first. A SYSTEM-owned sidecar without the user's ACE makes every later
`mediaforge sync` fail with `attempt to write a readonly database` (`SQLITE_READONLY`).

Logs: `logs\mediaforge.log` (the daemon, with every child's own report; rotated
daily, 14 kept) and `logs\supervisor.log` (up, exited with its code, restarting).
State: `C:\ProgramData\media-forge\mediaforge.db`.

## Jellyfin as a Windows service

`service\Install-JellyfinService.ps1` registers the Jellyfin already installed
under `C:\Program Files\Jellyfin\Server` as the auto-start service
`JellyfinServer` (nssm, data dir `C:\ProgramData\Jellyfin\Server`). It does not
pick a version, and it keeps every argument space-free: nssm hands
`AppParameters` to the Win32 parser unquoted, so `--webdir "C:\Program Files\..."`
arrives as `--webdir C:\Program` and the server exits with `content directory is
either invalid or empty`. Jellyfin 12.x deletes the service on upgrade and treats
the tray app as the default, so a major upgrade means re-running this.

Then `mediaforge jellyfin-check` prints the three library ids; put them in `.env`
as `MF_JELLYFIN_LIB_MOVIES/SHOWS/ANIME` together with `MF_JELLYFIN_API_KEY`
(`POST /Auth/Keys?App=media-forge`). The refresh path is debounced (60 s), waits
for Jellyfin to report idle, and leaves the markers in place if the call fails.

None of this is required: with an empty `MF_JELLYFIN_API_KEY` the tool maintains
the clone tree and never contacts Jellyfin at all. Point Jellyfin at the clone
root, turn off its own metadata savers (this tool owns the NFOs), and set its
local metadata reader to NFO so a `tvshow.nfo` it did not write is not ignored.

## Tests

```powershell
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\ruff.exe check mediaforge plugins tests
```

The suite builds a real two-root library in a temporary directory and drives a
full reconcile against it, so it needs the symbolic-link privilege described
above. A test that cannot run without it is skipped, never silently passed.

## License

MIT - see [`LICENSE`](LICENSE).

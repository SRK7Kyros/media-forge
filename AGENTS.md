# media-forge — agent context

Maintains a Jellyfin-shaped **clone tree** beside an existing media library. Every
clone entry is a symbolic link, so deleting a source frees its bytes at once and
the dangling entry is swept within seconds. It is the non-destructive replacement for
`streaming-community`'s deleted `mediaforge/tools/migrate_jellyfin.py`, which restructured
the source in place. **Never call, restore or re-implement that tool.**

## Contract

- Source trees are read-only. A test fails if any file under a source root is
  modified, renamed or deleted (`tests/test_pipeline.py`).
- A target that the database does not claim is never replaced or pruned.
- `plan` must always equal what `sync` then does. A new operation kind needs a
  planner branch, a reconciler branch, and a test that observes both.
- `MF_LINK_MODE=symlink` is the default and the contract: a clone entry holds no
  bytes, so a deleted source frees them immediately. `MF_LINK_MODE=hardlink` is
  the pre-2026-11-13 behaviour and stays supported (same volume only,
  `mediaforge/config.py::validate` enforces it). A copy is never an acceptable fallback
  (it doubles 670 GB of media).
- **A title may itself be a directory link to another volume** (`streaming-community`
  places a title on a second content root and links it into the source tree).
  `scan.py` follows it at depth one only, names the *real* path in every
  `MediaFile.path` (so the clone link points at the volume that holds the bytes)
  while `relpath` stays logical, and refuses any link whose target is inside the
  root or contains it, or whose target was already visited. Deeper links are
  still never followed.
- **An unreadable title is not an empty one.** A title whose target cannot be
  enumerated (volume away, permission, transient I/O) is reported on
  `ScanResult.unreadable`; the planner and the liveness row pass keep every row
  under it and log a warning. Only a readable, genuinely empty title prunes.
- **Delete a directory as the real path or not at all.** `os.rmdir` on a junction
  removes only the link and `os.walk`/`shutil.rmtree` descend it, so every
  clone-side walk prunes reparse-point dirnames, `DIR_PRUNE` and
  `prune_empty_library_dirs` refuse one, and `fsutil.remove_empty_dir` is the only
  way they remove a directory.

## Layout

| path | role |
|---|---|
| `mediaforge/config.py` | `.env` + env → `Settings`; `validate()` is the only place that may reject startup |
| `mediaforge/scan.py` | one `stat` walk per root (a title-level link is followed); `signature` drives polling |
| `mediaforge/registry.py` | confidence competition between plugins |
| `mediaforge/planner.py` | diff → ordered `Op` list; owns every prune decision |
| `mediaforge/reconciler.py` | executes `Op`s; journaled, row-before-syscall |
| `mediaforge/events.py` | OS events as *hints* (watchdog); a share root is polled instead |
| `mediaforge/watcher.py` | the arm/settle/min-gap gate: an event or a signature arms a root |
| `mediaforge/daemon.py` | the loop: decides *when*, spawns `mediaforge sync`/`sweep` children; its first tick reconciles only the roots `drift` says changed (a full pass when no signature was recorded), after `MF_STARTUP_DELAY_SECONDS`; owns the per-state-dir process mutex and stops when its supervisor pid is gone |
| `mediaforge/drift.py` | a root's recorded `stat` signature vs one walk taken now; answers the first tick and writes nothing |
| `mediaforge/liveness.py` | prunes entries whose source is gone, on its own clock; the clone-tree pass keeps a budgeted, resumable schedule in the database |
| `mediaforge/jellyfin_audit.py` | Jellyfin's location list vs the clone root, and paths that no longer resolve |
| `mediaforge/posters.py` | `posters`: the art Jellyfin reads from the clone (title, season and episode files), from a metadata mirror first and TMDB only for what the mirror lacks |
| `mediaforge/state.py` | SQLite: provenance, NFO hashes, run journal, lock |
| `mediaforge/naming/seasons.py` | absolute episode numbers → a provider's season layout |
| `mediaforge/naming/derived.py` | a folder's season/episode numbers from its derived record, never from its name (`docs/derived-layouts.md`) |
| `mediaforge/episode_titles.py` | an episode's `<title>`: its TMDB runtime over the season median against the provider's own labels (`docs/episode-titles.md`) |
| `plugins/*.py` | one module per source shape (`detect` + `plan`) |
| `plugins/anime_seasons.json` | season-layout snapshots, one entry per mapped show |
| `plugins/anime_derived.json` | derived layouts, **generated** by `anime-layout`, one entry per source folder |
| `plugins/anime_specials.json` | measured TheTVDB episode ids for the specials a layout appends |
| `plugins/anime_refusals.json` | the reviewed refusals `--check` accepts, with their reasons |
| `service/Install-MediaForgeTask.ps1` | registers the task (boot + logon + 1-min net, hidden launcher, `IgnoreNew`) |
| `service/launch-daemon-hidden.vbs` | the task's action: starts the supervisor with `SW_HIDE` |
| `service/Start-MediaForge.ps1` | the supervisor: one mutex, one python child, restart forever, `logs\supervisor.log` |

## Conventions

- uv-managed, Python 3.11, ruff line length 100 (`E,F,W,I,B,UP`), pytest.
- `mediaforge/` package, tests import it as `from mediaforge.x import y` (there is a
  `tests/__init__.py` so the suites can share `conftest` helpers).
- Functions small, no mutation of dataclass inputs, no `print` in library code
  (the CLI prints; everything else logs through `mediaforge`).

## Environment on this host

- Real sources: **one root per downloader plugin**, because `streaming-community`
  stores its library as `content/<plugin id>/<title>/` since 2026-11-28 —
  `MF_SOURCE_ANIMEUNITY=D:\Shows\streaming-community\animeunity` and
  `MF_SOURCE_STREAMINGCOMMUNITYZ=D:\Shows\streaming-community\streamingcommunityz`,
  both pinned with `MF_PLUGIN_OVERRIDE_*=streaming_community` (a per-source root
  holds only title folders, so the JSON-sidecar score alone stays below 0.60).
  The plugin sends absolute-numbered anime runs (`<Folder> <res> - E001.mkv`) to
  the anime library, through `plugins/anime_seasons.json` when the show is mapped
  (One Piece gets its TMDB arc seasons) and flat `Season 01` with
  `displayorder=absolute` otherwise. A show the provider split into one entry per
  season (`My Hero Academia`, `My Hero Academia 2`, …) folds those siblings onto
  one folder as seasons 1-N (`mediaforge/naming/split_seasons.py`; the rule and
  its catalogue measurement are in `README.md`, *Anime season layout*).
  **A folder listed in `plugins/anime_derived.json` is numbered from its record,
  never from its name** (`mediaforge/naming/derived.py`, `docs/derived-layouts.md`):
  `base` is how many of the show's episodes aired before its first file, and the
  provider's season sizes turn that position into `(season, episode)`. It exists
  because the fold above restarts `Jujutsu Kaisen 2` at `S02E01` when TMDB files
  that series inside season 1 (`S01E25`-`S01E47`). A folder with no record keeps the
  old behaviour on purpose - One Piece's 796 absolute-numbered episodes must not be
  re-split to match prose. **The document is generated, never hand-built**:
  `mediaforge anime-layout --offline` resolves each folder's anime from the
  downloader's page payload (`mal_id`, else `anilist_id` - **never the number in the
  folder URL, which is animeunity's own**), takes every offset from the pinned
  AniBridge `state/cache/anibridge/mappings.json` (`{"mal:<id>": {"tmdb_show:<id>:s<k>":
  {"<source>": "<target>"}}}`, sha256 `7d3ab8d4…4aba8e`, schema 3.0.3) and writes the
  file; a second run rewrites the same bytes. A page that states **neither** id is
  ranked by title instead (`mediaforge/title_identity.py`: TMDB `/search/movie` -> the
  snapshot's reverse edge -> the MAL entry confirms it, exactly one identity or a
  refusal - Jikan `/anime?q=` cannot help, it answers HTTP 500 `text index required`).
  `--check` exits 1 on drift **and** on a refusal that is not in the reviewed
  `plugins/anime_refusals.json` (a listed refusal keeps printing and stays green; a
  stale line does not). One `tmdb_show` is one tile: the earliest release is the root and
  owns `tvshow.nfo` (`<tmdbid>` + `<displayorder>aired</displayorder>`), every other
  release carries `merge_into`, writes no `tvshow.nfo`, and does write the tile-wide
  `season.nfo`; `mediaforge/fold_completion.py` removes the clone entries a scoped
  fold displaced. **A main-chain special whose target is `s0` is appended to the end
  of the season it continues** (`last + k`), because that is where the story puts it;
  a non-chain `s0` stays in Specials. **A season-0 episode number must never be
  carried between TVDB and TMDb as if it named the same episode** - AoT's Final
  Chapters are TMDB s0 E36/E37 but TVDB s4 E29/E30, while TVDB s0 E36/E37 is a
  *different pair* TMDB calls s0 33-34; resolve each provider through that folder's
  own edge and write both ids into the appended `.nfo` (`plugins/anime_specials.json`
  holds the measured TVDB ones). Proved on one title first with `plan --only`/
  `sync --only` (a scoped run plans that folder alone, reports the others
  `unchanged`, requests no library refresh); artefacts in
  `C:\ProgramData\media-forge\proof\2026-12-07-haikyu-4p2\` and
  `…\2026-12-09-aot-final-chapters\`.
  **Both name orders are read** - `<Folder> <res> - E001.mkv` and, since
  2026-12-05, `<Folder> - E001 1080p.mkv` - because the downloader moved the
  resolution behind the episode label and a half-migrated tree holds both at once.
  Anchoring the episode on the end of the name read every renamed folder as one
  movie and collapsed its episodes onto a single target (the same shape as the
  2026-11-28 pass); fixed in `b48d72b`, pinned by
  `tests/test_streaming_community_absolutes.py::test_a_mixed_folder_of_both_name_orders_plans_every_episode`.
  **A third shape names a run**: `- E0185-E0188 480p.mkv` is ONE episode covering
  those labels (the downloader merges an arc), planned as `S01E185-E188` plus
  `<episodenumberend>188</episodenumberend>` in its episode `.nfo`. Jellyfin 12.4
  reads the span from the name up to 999 and loses it at four digits (measured:
  `S01E1000-E1002` with no NFO gave episode 1000 with no end), so the NFO is
  written for every run. Pinned by `tests/test_streaming_community_multiepisode.py`.
  **An episode's name is derived, not its label** (`mediaforge/episode_titles.py`,
  `docs/episode-titles.md`): the width of a TMDB episode in labels is its `runtime`
  over the season median, the provider's own label list says which it serves, and
  TMDB's `(1/2)` marker names the second half. The name rides in the episode `.nfo`
  as `<title>`, in the library's language (`it-IT`, `en-US` only for TMDB's
  placeholders), because the displayed name was server state from the
  internet-providers era and nothing durable named a rebuilt item. A title that
  does not close at the provider's last label, has an episode without runtime, or
  is not one ordinary TMDB season is refused whole. It runs inside every `sync`
  from `state/cache/tmdb-titles` and changes no layout; `MF_EPISODE_TITLES=false`
  turns it off.
  The old `animeunity` root at `D:\Shows` was removed on
  2026-11-28; the `animeunity` plugin stays for a tree of that shape. Clone root:
  `D:\Media\Jellyfin`.
- State/logs: state `C:\ProgramData\media-forge`, **logs `D:\Code\media-forge\logs`**
  (`mediaforge.log` = the daemon and every child's report, `supervisor.log` = up /
  exited / restarting; gitignored, never inside the clone). Scheduled task `MediaForge`
  runs as **the user** at startup, at logon and on a 1-minute repetition, elevated,
  `IgnoreNew`, `Hidden`, no execution limit; its action is
  `wscript.exe service\launch-daemon-hidden.vbs`, which starts
  `service\Start-MediaForge.ps1` hidden at create time. That supervisor holds
  `Global\MediaForgeSupervisor-<hash>` and restarts `mediaforge daemon` forever (60 s
  on exit 4, 30→300 s backoff on a short-lived child); `daemon` holds its own
  `Global\MediaForgeDaemon-<sha1(state_dir)>` mutex and exits 4 when taken. The
  supervisor exports `MF_SUPERVISOR_PID`, which the daemon polls every 5 s: on the
  supervisor's death it stops (finishing any run in flight first) instead of
  orphaning the state mutex. The supervisor in turn watches **its own launcher**,
  because Task Scheduler's End stops only the `wscript` - so
  `Stop-ScheduledTask MediaForge` takes the supervisor and the daemon down in ~3 s
  (measured 2026-12-10: 3 s, then a clean start). Measured 2026-12-10: kill the
  supervisor → daemon gone, back in 43 s via the 1-minute net (`RestartOnFailure`
  alone did **not** bring it back); kill the daemon → back in 30 s; a hand-started
  second daemon exits 4 in 0 s. **S4U, not Password**: Task
  Scheduler cannot copy a stored credential, so `LogonType Password` needs
  `Install-MediaForgeTask.ps1 -AccountPassword <windows password>` (or
  `OC_ACCOUNT_PASSWORD`); without one the script registers S4U and says so. `.venv`
  carries the one runtime dependency, `watchdog>=4`; the daemon spawns its children
  with `sys.executable`, so the launcher's `.venv\Scripts\python.exe` is the
  interpreter that matters.
- Running `sync` (or `sweep`) while another writer runs returns exit code 4 — that is
  the lock, not a bug. `daemon` is the designed exception: it takes no *state* lock,
  spawns writers as children, and treats a child's 4 as "someone else is writing" and
  retries after its backoff. (Its own mutex is a process guard, not a database lock.)
- **The fold is applied** (2026-12-09): 38 entries in 9 tiles, one tile per show, and
  every duplicate part tile is gone — the parked plan in
  `docs/anime-fold-2026-12-08.md` (seven shows, 426 links re-pointed, 12 tiles and
  426 episode ids recreated, 405 Intro + 414 Outro segments at stake) was released and
  landed, so those episode ids are new and IntroSkipper's rows keyed to the old ones
  are orphans (it keys on item id; see "a rename is a new Jellyfin item id" in
  `docs/derived-layouts.md`). Measured 2026-12-09: 405 of 5127 episode ids replaced,
  780 plugin segment rows left keyed to 402 dead ids, anime Intro coverage unchanged
  (4976) and Outro 4265 → 4226 at the fold, **4268** after the authorised 2026-12-09
  rescan returned the 42 (Fairy Tail S2/S3; the 12-08 pass was cut by a server restart,
  not a detector verdict), `jellyfin.db` carrying no
  orphan row. Numbers and commands: `docs/anime-fold-2026-12-08.md`; the residues and
  what would close them: `docs/debt.md` (D1-D2, N1-N2; D3 closed 2026-12-09).
  `merge_into` on a record does the folding; a scoped
  `sync --only` leaves the displaced entries to `mediaforge/fold_completion.py`.

## Publishing

- The tracked tree carries no secrets. `.env` is gitignored and is the only file
  holding the Jellyfin key and library ids, so it never enters a commit.
- `example.env` is the public file and is a contract, because `init` copies it:
  every `MF_*` key the code reads must be documented there, and no
  `MF_SOURCE_*` may be enabled by default. `tests/test_example_env.py` enforces
  both, and both of its assertions fail on the pre-fix file.
- CI runs on `windows-latest` on purpose: the suite builds a real NTFS tree with
  symbolic links, so a Linux runner would prove nothing about the contract.

## Traps measured on this host (do not re-learn them)

- **Artwork must be a file in the clone, because Jellyfin's images cascade with the item.**
  Every image the server holds is a `BaseItemImageInfos` row naming a file under its own
  `metadata/library`; deleting an item's `CollectionFolder` deleted all of it (2026-12-10: the
  Anime library's 5 158 items → 0 image rows while the untouched Movies/Shows libraries kept
  328/818). A file in the clone is served from there and re-adopted by any scan.
  `mediaforge posters` (and `sync`, under `MF_ART_ENABLED`) writes `poster.jpg`, `backdrop.jpg`,
  `logo.png`, `landscape.jpg` per title, `poster.jpg` per season and `<video stem>-thumb.jpg`
  per episode. The roots are read in order: `MF_ART_MIRROR` (a shadow copy), then the
  server's **live** `metadata/library` (path from `/System/Info`'s `InternalMetadataPath`),
  then TMDb. The live tree is not optional - an image the server fetched for an item lives
  only there, so without it the item keeps its art as server state (measured 2026-12-10:
  exactly 6 rows did, five films' `landscape.jpg` that no snapshot holds and one episode's
  poster). **That tree stores every item's Primary as `poster.jpg` whatever the kind**, so an
  episode is read under that name and written under the clone's. **An episode no still exists
  for gets a frame of its own video** (`mediaforge/thumbs.py`, `MF_ART_FRAME_FALLBACK`, on by
  default; `posters --no-frames` turns it off for one run): one ffmpeg frame at
  `FRAME_POSITION` = 10 % of the runtime, stepped through `FRAME_RETRIES` (18/26/35/45/60/75 %)
  when the frame is black (`YAVG` < 24) or uniform (`YMAX-YMIN` < 12) - a refusal, never a black
  tile. **A still always wins**: the mirror (and TMDb, for titles and seasons) is asked first,
  a frame is written only when it answered nothing, and the frame thumb carries a JPEG `COM`
  marker so the next run re-asks for a still and lets one replace it, while a real still is
  never touched. The frame fallback is why `MF_FFMPEG`/`MF_FFPROBE` exist. Measured
  2026-12-10: 463 thumbs filled (mean 32 180 B, median 0.40 s per frame, 0 refusals), the
  4 663 thumbs already there byte-identical, and a second pass wrote nothing. The cascade, the
  names and the measurements: `docs/anime-mixed-library.md`.

- **Jellyfin's `DisplayOrder` is sticky and an NFO cannot clear it.**
  `MetadataService.MergeDisplayOrder` only assigns when the *source* value is
  non-empty, even with `ReplaceAllMetadata` — so a stored `absolute` survives any
  number of rescan and refresh runs. Changing it means `POST /Items/{id}` with
  `DisplayOrder` set (which queues a full refresh itself), and that endpoint writes
  every other field unconditionally, so round-trip the full DTO from `GET /Items/{id}`
  instead of posting a partial one. **On 12.4 that read is `/Users/{uid}/Items/{id}`:
  `GET /Items/{id}` answers 400 while `POST /Items/{id}` keeps working** (measured
  2026-11-30 on `My Hero Academia`, whose split seasons made the same clear
  necessary). The valid values for the TMDB provider are
  `originalAirDate|absolute|dvd|digital|storyArc|production|tv`; empty = the
  provider's own seasons. **An absent element never clears it, a stated one is applied** — measured 2026-12-07 on `Haikyu!! 4 Part 2 (2020)`: a series NFO that omitted
  `displayorder` left the stored `absolute` in place (`SeriesNfoProvider` ran, the
  item kept it), and adding `<displayorder>aired</displayorder>` to the same file
  flipped the item to `aired` with no API call - XbmcMetadata passes the token into
  `VideoDisplayOrder`. Under `aired`, `S04E14` resolves to TMDB season 4 episode 14;
  under the `absolute` it had, the same pair maps to the show's 14th episode overall,
  so the NFO sets an order even though it cannot clear one. The API call stays the
  tool for a title whose layout keeps absolute numbers. One Piece (series
  `864fc5f1…`) carried `absolute` from the flat era and was cleared that way on
  2026-11-12; its seasons are now
  49/55/47 episodes (TMDB arcs 17–19) with absolute episode numbers inside them.
- **Arc seasons arrive unnamed unless TMDb's `ImportSeasonName` is on.** The plugin
  ships it `false` (`Jellyfin.Plugin.Tmdb.xml`), so a mapped show reads "Season 17";
  `POST /Plugins/b8715ed1-6c47-4528-9ad3-f72deb539cd4/Configuration` with
  `ImportSeasonName=true` plus a `FullRefresh` of each season renames them to
  "Saga Di Dressrosa (2)" / "Saga di Zo" (TMDB in the library's metadata language;
  `en-US` gives "Dressrosa (2)").
- **A moved target is one write *and* one prune under the same source key.** A season
  change plans `LINK_CREATE` at the new path and `FILE_PRUNE` of the old one, both
  carrying that source; links reconcile before prunes, so deleting the row by source
  alone discards the row the same run just wrote — 151 One Piece episodes moved into
  arc seasons and `verify` reported all 303 files as orphans (2026-11-12).
  `Reconciler._forget_pruned` deletes only while the row still names the pruned path,
  and `_prune_ops` skips a target `build()` already pruned, so one move counts once
  (it reported `pruned 302` for 151 files before that).
- **An identical but unclaimed target is adopted, not orphaned.** `_link_kind` returns
  `LINK_ADOPT` when the target is already the link the tool would create (a symbolic
  link naming the source, or a hard link of it) and has no row. Without it `plan` is
  a no-op and an orphan can never be reclaimed - a `verify`-red tree that no number
  of syncs repairs. The hard-link branch keeps the old `st_nlink > 1` safety line:
  `st_nlink == 1` means the source was *moved* into the clone, and adopting it would
  let a later prune delete its only copy.
- **A symbolic link needs `SeCreateSymbolicLinkPrivilege`.** An elevated process or
  Windows Developer Mode has it; a Medium-integrity shell has neither, and
  `os.symlink` fails with WinError 1314. `mediaforge status` prints the mode and
  `validate()` warns. Never run `sync` from a plain shell against a real clone root
  in symlink mode: it would unlink a target and then fail to recreate it. The
  `MediaForge` task runs elevated, so it is the only writer that matters.
- **A directory junction is not a symlink to Python, and its target is global.**
  Measured 2026-12-05 on this host's Python 3.11: `os.path.islink` is False,
  `os.lstat` carries `FILE_ATTRIBUTE_REPARSE_POINT` (that is the only test),
  `os.stat` answers the target's `(st_dev, st_ino)`, `os.path.realpath` resolves
  it, `os.walk(..., followlinks=False)` *descends* it, and a dangling junction
  keeps `lexists` True while `isdir`/`scandir` fail. Because a junction is
  resolved in the global device namespace, a Windows service such as
  `JellyfinServer` (LocalSystem) resolves it exactly as an interactive session
  does; only `subst`/`DefineDosDevice` drive letters are per-session. And
  `os.rmdir` on a junction removes only the link while `shutil.rmtree` descends
  it - a delete must go to the real path or refuse.
- **A volume serial can be larger than SQLite's signed INTEGER.** `st_dev` and
  `st_ino` are unsigned 64-bit on Windows and `E:`'s serial is
  12430743608705892622, so the *first* linked title on `E:` failed its
  `LINK_CREATE` with `Python int too large to convert to SQLite INTEGER` while
  the scan itself was correct. Every identity column write and every lookup that
  compares one goes through `fsutil.sqlite_int` (two's complement into the signed
  range), and `fsutil.entry_owned_by` compares through it too; a value that
  already fitted is stored unchanged, so no row needed migrating.
- **Legacy hard links are reclaimed through the recorded inode.** Rows written
  before the symlink switch record the file inode, not a link target;
  `fsutil.entry_owned_by` accepts either a link naming the source or a hard link
  whose inode is the recorded one. Without that branch every orphan from the
  hard-link era is refused as "not a link this tool created" and keeps its bytes.
- **A symbolic link does not disappear when its target does.** It dangles, and
  Jellyfin reports it as an error, so `mediaforge/liveness.py` sweeps rows whose source has
  been missing for `MF_LIVENESS_GRACE_SECONDS` (default 2 s). A delete event
  schedules that sweep a window later and an idle sweep runs every
  `MF_LIVENESS_INTERVAL_SECONDS` (default 30 s, `0` disables it) for anything the
  events missed, then removes the folder NFO and the now-empty directory. The grace
  window is what keeps a downloader's delete-and-recreate from flapping the mirror.
- **The chain must not depend on the database remembering the entry.** The row
  sweep answers "does this row's source still exist"; a second pass walks the clone
  tree every `MF_ORPHAN_SCAN_INTERVAL_SECONDS` (default 6 h) and removes a
  dangling link whose target is under a source root even when no row explains it -
  after a restored `mediaforge.db`, or a run killed between the link and its row.
  It is also the only thing that clears a `movie.nfo` left in a title folder whose
  rows were pruned by a process that then died. Provenance there is the link's own
  target, never its absence from the table. **Its schedule lives in the database,
  not in the process**: the daemon starts a `sweep` child every 30 s, and a
  per-process clock made every one of them walk all 16 566 entries of the clone.
  `sweep` now walks only when `orphan_scan_next_ts` says so, within a declared
  budget - `MF_ORPHAN_SCAN_BUDGET_ENTRIES` links (2000),
  `MF_ORPHAN_SCAN_MAX_SECONDS` (60), `MF_ORPHAN_SCAN_LINKS_PER_SECOND` (200) -
  resumes from `orphan_scan_cursor`, and wakes early only for a run that began
  after `orphan_scan_done_ts` and never finished; a second sweep that meets one
  running exits 4 rather than queueing. A link a row still names is left to
  the row pass, because the grace window a downloader's delete-and-recreate needs
  is that pass's; a rowless one is removed the first time a walk sees it, since
  the process that would have remembered a first sighting does not outlive the
  command. `sync --full` and the daemon defer to that clock; a bare `sweep` walks
  now, and `sweep --tree-due` is how a timer says "only if due". Operation counts
  and how to re-measure them: `docs/sweep-budget.md`.
- **A source root that is not readable suspends pruning for everything under it.**
  An unplugged drive reads exactly like "every file was deleted", and 1 100 rows
  would be dropped (and every library marked dirty) before anyone noticed. The
  sweep skips a root whose path is not a directory, reports `paused_roots`, and
  resumes on its own; the watch log prints the transition once.
- **A removed `MF_SOURCE_*` survives in a running daemon's children.** `config`
  loads `.env` into `os.environ`, and the daemon spawns `sync`/`sweep` children
  that inherit it; deleting the key from `.env` does not remove it from the
  already-started process. On 2026-11-28 the stale `MF_SOURCE_SHOWS` still named
  the library's *parent* after the per-source split, so a child synced
  `D:\Shows\streaming-community` and every video landed under a show named
  `animeunity` / `streamingcommunityz` (332 links, ~1 900 links pruned). Tell:
  `mediaforge status` listed a `shows` root that was no longer in `.env`. After
  editing the source set: stop the task, **kill the `-m mediaforge daemon` pair**,
  start it again, and confirm `status` names exactly the configured roots.
- **`repointed N` on nearly every shows run is `streaming-community` rewriting the
  source, not a link bug.** `refetch --resolution-only` replaces a file (new inode)
  and the clone keeps the old one until the next pass relinks it, so a steady trickle
  is expected while that process runs.
- **An event is a hint, never a statement, and silence is never evidence.**
  `mediaforge/events.py` only says "look at this root"; the reconcile that follows
  re-walks the root and diffs the `stat` signature, which is the truth. Three rules
  follow, all of them measured behaviour of the backends: a queue deeper than
  `OVERFLOW_THRESHOLD` (10 000) is *dropped* and answered with a full pass plus a
  sweep, because replaying a stale burst is worse than rescanning - and `watchdog`
  never surfaces `ERROR_NOTIFY_ENUM_DIR`/`IN_Q_OVERFLOW`, so the depth is the only
  overflow witness; a root on a share (`is_network_path`: UNC, `DRIVE_REMOTE`, or a
  POSIX mount whose fstype is in `NETWORK_FS`) is **polled** on
  `MF_POLL_INTERVAL_SECONDS`, never watched; and the 6 h full pass and the idle
  sweep exist because both inputs can be silent. `MF_WATCH_MODE=poll` disables
  events everywhere, and is what the daemon falls back to when `watchdog` is
  missing - correct, just later.
- **A delete only *schedules* a sweep, one grace window later.** The event is not
  the pruning decision: reacting to it directly would flap the mirror every time a
  downloader replaces a file (remove, then re-add seconds later). The daemon fires
  `sweep --grace 0` when that window has passed, so it is applied once, by the
  scheduler. An **idle** sweep has no earlier observation to compare against, so it
  passes no `--grace` and the child applies the configured window itself (it waits
  only when something is pending) - otherwise the safety net could never prune a
  source whose delete event was missed, which is the one case it exists for. An
  overflowed queue waits the same window before sweeping.
- **`MF_CLONE_ROOT` is not proof that a library holds only the clone tree.** Jellyfin's
  `/Library/VirtualFolders` carries a `Locations` list per library, and a second entry
  is a tree this tool never writes and never prunes: on 2026-12-02 the Shows library
  also named a `raiplay` folder under `D:\Shows`, deleted on 11-28, and nine items
  (six episodes, a season, a series and the folder) survived the completed full scan
  of 12-01 because Jellyfin
  skips a location whose path does not exist ("Skipping realtime monitor ... because
  the path does not exist") and 12.4's item DTO carries no missing flag. The location
  was removed by hand that evening - no code path here creates or removes one, which
  is exactly why the check has to read the list rather than assume it. `jellyfin-check`
  now carries the list through (`LibraryRef.locations`) and exits 1 for any location
  that is not `<clone root>/<library dir>`, then walks each managed library's items and
  reports the paths that no longer resolve (`mediaforge/jellyfin_audit.py`;
  `--no-ghosts` skips the walk, and the ghost list is an observation outside the exit
  code so skipping it can never turn a red check green). Both passes read only -
  nothing is deleted and no scan or refresh is triggered, because cleaning a library
  is a human's decision. For the same reason `liveness.py` refuses to unlink anything
  outside the clone root: its
  provenance claim is "this tool made the entry", which a row naming a path elsewhere
  cannot support (measured: without the guard the sweep deletes a real file there).
- **Never pipe a native child's stderr into a pipeline with
  `$ErrorActionPreference='Stop'`.** `& python ... 2>&1 | ForEach-Object` turns
  each stderr line into an ErrorRecord, the first throws, the pipe closes and the
  child dies: a 30 s crash loop whose only trace is a repeating `daemon: N root(s)`
  line. `service\Start-MediaForge.ps1` redirects to `logs\daemon.out|err` instead.
- **The supervisor survives a branch switch, so a rename breaks it silently.** The
  python child is started once and keeps running against the tree it started in:
  renaming the package (`src/` → `mediaforge/`, 2026-11-20) left a `-m src` watcher
  alive, holding the DB lock, importing the old module, until its next reconcile died
  with `FileNotFoundError: ...\src\naming\franchise_rules.toml`. `plan()` failing means
  no op ran, so nothing was pruned — the mirror simply stopped tracking. The launcher
  re-reads the layout on every task start, so the repair is `Stop-ScheduledTask
  MediaForge`, kill the leftover `-m src` pair, `Start-ScheduledTask MediaForge`. Proof
  it is healthy: a fresh `daemon: N root(s) via watchdog` line, both roots' `last scan`
  moved, and `mediaforge status` naming the newest run with trigger `daemon`.
- **Task identity and the SQLite sidecars must match.** `mediaforge.db-wal/-shm`
  are created by whoever writes first; a SYSTEM-owned sidecar without the user's
  ACE makes every user-side write fail with `attempt to write a readonly database`
  (`SQLITE_READONLY`, 8 — distinct from `CANTLOCK`, 1032). Grant
  `DESKTOP-1EHVJ82\Giulio:(OI)(CI)M` on the state dir and keep the task as the user.
  (Substitute the machine and account that own the state dir for that pair.)
- **nssm passes `AppParameters` through the Win32 parser unquoted**, so an argument
  value with a space truncates at it. `Install-JellyfinService.ps1` passes only
  space-free paths and relies on `AppDirectory` for the rest.
- Elevated work goes through the `MediaForgeAdmin` scheduled task (RunLevel Highest,
  S4U): drop a `job.ps1` into `C:\ProgramData\media-forge\admin` and
  `Start-ScheduledTask -TaskName MediaForgeAdmin`; output lands in `admin\job.log`,
  and the job file is deleted before it runs to completion, so it cannot re-run.
  That task is a standing privilege boundary — remove it with
  `Unregister-ScheduledTask -TaskName MediaForgeAdmin -Confirm:$false`.

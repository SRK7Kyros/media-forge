# One tile per anime: the fold plan (2026-12-08)

Status: **stage 2 applied to Haikyu!! (2026-12-09); the other six shows still
plan-only.** Stage 1 (posters and identity) is applied. The Haikyu!! apply, its
read-back and the one gap it exposed are recorded in "Applied: Haikyu!!" below.

Companion data: `docs/anime-fold-plan-2026-12-08.csv` — one row per media file of
the seven shows, 819 rows, with the current clone path, the target clone path,
season, episode, absolute position and a `status` of `unchanged`, `relink`,
`keep-local-extra` or `unchanged-special`.

## Why

The Anime library holds 42 series tiles for 27 shows and 3 films:

| group | count | what it is |
|---|---|---|
| single-folder shows | 20 | one source folder, one tile, nothing to fold |
| mother tiles of split shows | 7 | the tile the parts should join |
| **part tiles** | **12** | the same show again, one season each |
| films | 3 | a movie inside a tvshows library |

The 12 part tiles are the duplication: `Attack on Titan 3 Part 2`,
`Attack on Titan - The Final Season`, `Attack on Titan - The Final Season Part 2`,
`Demon Slayer - … Mugen Train Arc`, `… Entertainment District Arc`,
`… Swordsmith Village Arc`, `… Hashira Training Arc`, `Fairy Tail Final Series`,
`Haikyu!! 4 Part 2`, `Jujutsu Kaisen 3 - The Culling Game Part 1`,
`My Hero Academia Final Season`, `Solo Leveling 2 - Arise from the Shadow`.
A poster cannot fix that: one show under two tiles is one show twice.

## The rule

Every show is re-pointed to the mother tile. A file's target is decided by its
**position in the show's file order** (the source folders in airing order, files
in `E<number>` order), mapped through TMDB's cumulative season sizes:

```
position 1..S1            -> Season 01, E<position>
position S1+1..S1+S2      -> Season 02, E<position-S1>
...
```

No title is parsed for a season; no file is dropped, renamed in the source or
copied. The source tree is read-only (`D:\Shows\streaming-community`); only the
clone's links move. The arithmetic has to land **exactly** on the last episode of
the last TMDB season, or the show is refused by name — nothing here is refused.

Measured against live TMDB (it-IT) on 2026-12-08:

| show | TMDB | TMDB seasons | source folders folded | files | placed | declared | relink |
|---|---|---|---|---|---|---|---|
| Attack on Titan | 1429 | 25/12/22/28 | 6 | 87 | 87 | 87 | 38 |
| Demon Slayer | 85937 | 26/7/11/11/8 | 5 | 63 | 63 | 63 | 37 |
| Fairy Tail | 46261 | 48/48/54/25/51/39/12/51 | 3 | 328 | 328 | 328 | 280 |
| Haikyu!! | 60863 | 25/25/10/25 | 5 | 85 | 85 | 85 | 12 |
| Jujutsu Kaisen | 95479 | 59 (one season) | 3 | 59 | 59 | 59 | 35 |
| My Hero Academia | 65930 | 13/25/25/25/25/25/21/11 | 8 | 171 | 170 | 170 | 11 |
| Solo Leveling | 127532 | 25 (one season) | 2 | 26 | 25 | 25 | 13 |
| **total** | | | **32** | **819** | **817** | **817** | **426** |

`unchanged` = the file already sits at its target path (391 files).
`relink` = the same source file, a new clone path (426 files).
The two files that are not `placed` are the two exceptions below.

## The two exceptions

- **`My Hero Academia 2 (2017) - E00 1080p.mkv`** — TMDB season 2 has 25 episodes
  and this file is not one of them; the downloader numbered it 0. It stays at
  `My Hero Academia (2016)/Season 02/My Hero Academia (2016) - S02E00.mkv`, the
  path it has today. No provider episode is invented for it and the 25 real
  episodes keep their numbers.
- **`Solo Leveling (2024) - SP01 1080p.mkv`** — an extra the downloader files
  with the series. It stays at `Season 00/S00E01`, which is also what
  IntroSkipper's config expects (`AnalyzeSeasonZero=false`). TMDB's 25 episodes
  come from the 12 + 13 numbered files.

## Haikyu!! season 4, worked end to end

The worksheet the fold is judged by: the mother holds 13 files of season 4, the
part holds the other 12, and TMDB's season 4 has 25. Positions 61-73 are
`Haikyu!! 4` E01-E13 and already sit at `S04E01-E13`; positions 74-85 are
`Haikyu!! 4 Part 2` E01-E12 and move to `S04E14-E25`:

| source file (`Haikyu!! 4 Part 2 (2020)`) | position | target |
|---|---|---|
| `- E01 1080p.mkv` | 74 | `Haikyu!! (2014)/Season 04/Haikyu!! (2014) - S04E14.mkv` |
| `- E02 1080p.mkv` | 75 | `… - S04E15.mkv` |
| `- E03 1080p.mkv` | 76 | `… - S04E16.mkv` |
| `- E04 1080p.mkv` | 77 | `… - S04E17.mkv` |
| `- E05 1080p.mkv` | 78 | `… - S04E18.mkv` |
| `- E06 1080p.mkv` | 79 | `… - S04E19.mkv` |
| `- E07 1080p.mkv` | 80 | `… - S04E20.mkv` |
| `- E08 1080p.mkv` | 81 | `… - S04E21.mkv` |
| `- E09 1080p.mkv` | 82 | `… - S04E22.mkv` |
| `- E10 1080p.mkv` | 83 | `… - S04E23.mkv` |
| `- E11 1080p.mkv` | 84 | `… - S04E24.mkv` |
| `- E12 1080p.mkv` | 85 | `… - S04E25.mkv` |

13 + 12 = 25 = TMDB season 4. The part record in `plugins/anime_derived.json`
carries that position (`base: 73`, `files: 12`, first 14, last 25, no pin) and now
also `"merge_into": "Haikyu!! 4 (2020)"`, so the part is planned into the mother's
tile instead of a tile of its own; the derived-numbers test in
`tests/test_derived.py` is what proves the numbering did not drift.

## Measured cost of applying it

Read from the live server and both IntroSkipper stores on 2026-12-08, before
anything was applied. **Corrected the same day**: the first `intro_presence.py`
compared Jellyfin's 32-hex lowercase ids with the plugin's dashed uppercase GUIDs,
matched nothing and reported "0 segments". It normalises the two forms now (`norm()`),
and the work is real:

- **426 episode items** lose their Jellyfin id (one per `relink` file); each is
  recreated under the mother's path on the next scan.
- **12 series items and their season items** disappear (the part tiles), together
  with **174 episodes**: 157 of those carry an Intro and 165 an Outro. Per tile
  (episodes / with Intro / with Outro): AoT 3 Part 2 10/8/9, AoT Final 16/16/16,
  AoT Final Part 2 12/9/10, Demon Slayer Mugen Train 7/5/6, Entertainment District
  11/9/10, Swordsmith Village 11/9/11, Hashira Training 8/6/8, Fairy Tail Final 51/51/50,
  Haikyu!! 4 Part 2 12/12/11, JJK Culling Game 12/10/12, MHA Final 11/10/10,
  Solo Leveling 2 13/12/12. The reader was re-run twelve minutes later and every
  per-tile row came back identical (`tile_diff.py`, 0 tiles moved), so the store
  was quiet at that point; re-run `intro_presence.py` immediately before any apply,
  because the other session's write-back would land on these same rows.
- **0 watched episodes**: none of the 426 has `Played` or a playback position
  (`watched-cost.json`; the reader is proved by 34 played movies in the same
  library).
- **405 Intro + 414 Outro segments** sit on the 426 relinked episodes, and **all
  426 are already analysed**: 5 453 Intro and 5 120 Outro rows over 5 911 items
  (`jellyfin.db` `MediaSegments` `Type=5`/`Type=4`; the plugin's own
  `Segments`/`AnalyzedItems` agrees — 10 573 segments, 11 822 analyses of 5 911
  distinct items). Anime is analysed: 4 976 of its 5 127 episodes carry an Intro,
  4 265 an Outro. The fold therefore queues **426 re-analyses** and loses 405
  Intro + 414 Outro rows; no season-level state is lost (`SeasonStates` and
  `DisabledItems` are empty).
- The 12 tiles own 174 of those relinks; the other 252 are renumbers inside a
  surviving tile — Fairy Tail 229 (228 with Intro) and Jujutsu Kaisen 23 (20) —
  so they cost segment rows but do not remove a tile.
- Nothing at the source: 6 093 manifest entries, `0` differences before and
  after the stage-1 work (`manifest.py`, sorted SHA-256
  `17EEEC02DE56AE3AD014D8560980D51FEDCA72A9388216D77674912D6DFEF09C`).

## What "apply" needs in code — implemented, not run

The fold is a target change, not a new operation kind. `mediaforge/naming` answers
"this folder belongs to that mother" and emits the mother's path; the reconciler
already treats one moved target as one `LINK_CREATE` plus one `FILE_PRUNE` under
the same source key (see the AGENTS.md trap), so no new reconciler branch was
needed. What was added:

- **`merge_into` on a record in `plugins/anime_derived.json`** — for
  `Haikyu!! 4 Part 2 (2020)` it names `Haikyu!! 4 (2020)`, the sibling it
  continues. `derived._record` refuses it on the record's own folder, on a
  record that also carries `pin` (two ways to merge one show, pick one), and on
  two records naming different `tmdb` ids; the plugin refuses a name no title
  folder in the same source root carries, rather than planning a tile that does
  not exist. A folder without the key keeps today's behaviour, which is what
  leaves One Piece's 796 absolute-numbered files alone.
- The merged folder emits **no `tvshow.nfo` / `season.nfo`** of its own: the
  folder that owns the tile writes them, and a second copy would be a race
  decided by plan order. Episode NFOs are still written.
- **`--only` also matches the source folder**, and a scoped run keeps the prunes
  of the tile the folder is leaving (its first path component answers the name,
  year optional), so `--only "Haikyu!! 4 Part 2"` moves and cleans up in one pass.
- **`planner.build`** now stops treating a moved-from directory as "still
  planned" when no row remains in it, so the emptied part tile's `tvshow.nfo`,
  `season.nfo` and directories are pruned with it. Without that the tile stayed
  behind as an empty series in Jellyfin — the exact outcome the fold exists to
  remove.
- `tests/test_derived.py::test_a_scoped_plan_of_a_merged_record_is_what_the_sync_then_does`
  builds the five Haikyu!! folders on a real NTFS tree, syncs the part as its own
  tile, then proves the scoped **plan equals the sync** and that every link points
  at its part-2 source and the old tile is gone.

Do not pin any part folder to the mother's TMDb id: a stored `ProviderId` merges
two tiles by itself, duplicates the season and cannot be removed from the NFO
afterwards (AGENTS.md, 2026-12-07).

The scoped dry run against the live library is done:
`plan --only "Haikyu!! 4 Part 2"` → **52 ops** (12 `LINK_CREATE` into
`Haikyu!! (2014)/Season 04`, 12 episode NFOs, 28 prunes: the 12 links, their 12
NFOs, the old `tvshow.nfo` + `season.nfo`, `Season 04` and the tile folder), exit 0,
nothing written. The exact source → target pairing is in
`C:\ProgramData\media-forge\proof\2026-12-08-tile-identity\plan-haikyu-4p2-pairs.txt`;
the op list in `plan-haikyu-4p2.txt`; the plan-equals-sync probe on a scratch tree
in `merge_probe.py` / `merge_probe.out.txt`.

## Applied: Haikyu!! season 4, 2026-12-09

`python -m mediaforge sync --only "Haikyu!! 4 Part 2" --apply` (12:2x local):
**52 ops, exit 0** — created 12, nfo_written 12, pruned 28, the other root
unchanged. A re-`plan` straight after reported **0 ops / unchanged** on both
roots, so the run is idempotent and the plan is what the sync did.

Clone tree now: `Haikyu!! (2014)` 25/25/10/25 = **85 links**, every Season 04 row
pointing where it should (E01-E13 at `Haikyu!! 4 (2020)`, E14-E25 at
`Haikyu!! 4 Part 2 (2020)`). `Haikyu!! 4 Part 2 (2020)` is gone.

Jellyfin, after one scan of the Anime library (HTTP 204, visible in 10 s): one
series item (`Haikyu!! L'asso del volley`) with **85 episodes and 25 in season 4**;
the part tile no longer exists. Segment rows landed exactly as predicted: the 13
episodes that did not move kept **13 Intro + 13 Outro**; the 12 that moved have
no rows until IntroSkipper re-analyses them.

**The one gap: an emptied tile folder survives if art is left in it.**
`Stage 1`'s `posters` had written `poster.jpg` into `Haikyu!! 4 Part 2 (2020)`,
so the folder was not empty when its `DIR_PRUNE` ran. The reconciler answered
`not empty` — correctly, because a file the database does not claim is never
pruned — but **the run summary does not surface that outcome**, and
`liveness.prune_empty_library_dirs` treats any file outside `FOLDER_NFOS` as
"still has content", so no later sweep removes it either. Left alone this is a
series item with zero episodes: the exact ghost tile the fold exists to delete.
Here the poster and the folder were removed by hand after the sync.

So, for the remaining six shows: a part tile that `posters` gave art to will
leave that folder behind, and nothing reports it. Two honest options, either is
fine and neither is applied yet — delete the part folder's `poster.jpg` before
its scoped sync, or teach `prune_empty_library_dirs` that `poster.jpg` is art
this tool wrote (and let the same pass remove it). The second is the real fix.

## Not in this plan

- **`BLUE LOCK` and `My Hero Academia: Vigilantes`** are one tile each but their
  season shape disagrees with TMDB: BLUE LOCK is `S01 24 + S02 14` locally and
  one season of 38 on TMDB (14 files would move to `S01E25-E38`), Vigilantes is
  `S01 13 + S02 13` locally and one season of 26 on TMDB (13 files would move).
  Same mechanism, no tile disappears; parked until the seven folds are done.
- **Coverage gaps, not folds** — the library is missing episodes, which no
  renumbering can invent: Bleach 366/416 (TMDB season 2, 50 episodes, absent),
  Detective Conan 1154/1225, Dragon Ball Kai 159/158, One Piece 796/1180,
  Yu Gi Oh Sevens 82/92.
- **The three films** (`Blue Lock - Episode Nagi`, `Haikyu!! Movie - The
  Dumpster Battle`, `Jujutsu Kaisen - Hidden Inventory_Premature Death`) are
  movies sitting in a tvshows library, so Jellyfin scans each as a series with
  one episode. They have their own TMDB movie poster (stage 1); moving them to
  the Movies library is a separate decision, not a poster or identity fix.

## Identity of the 15 tiles that had no TMDb id (2026-12-08)

Each row was checked against live TMDB, not against the folder name: every part
tile's first episode resolves to the episode TMDB airs on that part's premiere
date (`tmdb-joins.json`), and the season totals match. The identity is recorded
here and carried by the poster; it is **not** written into Jellyfin as a provider
id, because a stored `ProviderId` merges the tile into the mother by itself and
cannot be undone from the NFO.

| tile | identity | range | first episode airs |
|---|---|---|---|
| Attack on Titan 3 Part 2 (2019) | tv/1429 | S03E13-E22 | 2019-04-29 |
| Attack on Titan - The Final Season (2020) | tv/1429 | S04E01-E16 | 2020-12-07 |
| Attack on Titan - The Final Season Part 2 (2022) | tv/1429 | S04E17-E28 | 2022-01-10 |
| Demon Slayer - Mugen Train Arc (2021) | tv/85937 | S02E01-E07 | 2021-10-10 |
| Demon Slayer - Entertainment District Arc (2021) | tv/85937 | S03E01-E11 | 2021-12-05 |
| Demon Slayer - Swordsmith Village Arc (2023) | tv/85937 | S04E01-E11 | 2023-04-09 |
| Demon Slayer - Hashira Training Arc (2024) | tv/85937 | S05E01-E08 | 2024-05-12 |
| Fairy Tail Final Series (2018) | tv/46261 | S08E01-E51 | 2018-10-07 |
| Haikyu!! 4 Part 2 (2020) | tv/60863 | S04E14-E25 | 2020-10-03 |
| Jujutsu Kaisen 3 - The Culling Game Part 1 (2026) | tv/95479 | S01E48-E59 | 2026-01-09 |
| My Hero Academia Final Season (2025) | tv/65930 | S08E01-E11 | 2025-10-04 |
| Solo Leveling 2 - Arise from the Shadow (2025) | tv/127532 | S01E13-E25 | 2025-01-05 |
| Blue Lock - Episode Nagi (2024) | movie/1104844 | film, not a series | 2024-04-19 |
| Haikyu!! Movie - The Dumpster Battle (2024) | movie/1012201 | film, not a series | 2024-02-16 |
| Jujutsu Kaisen - Hidden Inventory_Premature Death (2025) | movie/1338799 | compilation film, not a series | 2025-05-30 |

## Reproducing the CSV

`C:\ProgramData\media-forge\proof\2026-12-08-tile-identity\fold_plan.py` reads
the clone's link targets, the source folders and the season table above, and
writes `fold-plan.csv`, `fold-summary.json`. The CSV here is that output,
unmodified, on 2026-12-08.

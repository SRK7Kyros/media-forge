# A derived season layout

Where a source folder's season and episode numbers come from when its name is not
the answer. The document is `plugins/anime_derived.json`, **generated** by
`mediaforge anime-layout` - never hand-edited - and its consumers are
`mediaforge/naming/derived.py`, `mediaforge/naming/films.py` and the two plugins'
plan branches.

Three authorities, split on purpose:

| question | answered by |
|---|---|
| which anime is this folder | the downloader's page payload (`mal_id`, else `anilist_id`), never a name |
| where do its episodes sit | the pinned AniBridge `mappings.json` offset, never arithmetic on air dates |
| what shape is the tile | TMDB's own seasons; nothing here adds, removes or re-splits one |

## The defect it replaces

`mediaforge/naming/split_seasons.py` reads a trailing number in a folder name as a
season (`Fairy Tail 2` -> season 2) and restarts that folder's episodes at 1. It is
right for a provider that numbers its own siblings and wrong for one that does not:

| folder | name says | really is |
|---|---|---|
| `Jujutsu Kaisen 2` | S02E01-E23 | the show's second *series*: `S01E25`-`S01E47` (TMDB files it as one season) |
| `Fairy Tail Final Series` | S01 | the show's 8th season, `S08E01`-`S08E51` |
| `Haikyu!! 4 Part 2` | S01E01-E12 | `S04E14`-`S04E25` of Haikyu!! (2014) |

A folder with **no** record keeps the old behaviour, which is what leaves a
partial run (One Piece holds `E0385`-`E1180`) alone: re-splitting an
absolute-numbered season layout to match prose is exactly the mistake the record
exists to prevent.

## Identity: the downloader's own answer

1. `cache/library.json` (streaming-community's `cache/`) keys `animeunity/<folder>`;
   its `episodes[i][2]` is the folder URL.
2. That page's Inertia payload carries `props.anime.mal_id`. **The number in the URL
   is the downloader's anime id, not MAL's** - `.../anime/4945-attack-on-titan-...`
   is not MAL 4945. Read the payload.
3. When `mal_id` is null the payload's `anilist_id` is the identity instead: MAL
   filed Attack on Titan's Final Chapters as one two-episode entry (51535) while
   AniList has each half (162314 is part 2). Both keys are looked up in the snapshot,
   which is offline data - nothing is hand-built.
4. Jikan (one request per second, on-disk cache) supplies the kind of release, its
   published episode count and its aired window.
5. A page that states **neither** id is searched by title, never guessed.
   `mediaforge/title_identity.py` ranks TMDB `/search/movie` candidates against the
   page's own titles (site title, then `title_ja`, then `title_english`/`title_it`),
   keeps a film only when the title clears `MIN_TITLE = 0.80`, and maps it back to
   MAL through the snapshot's reverse edge (`Snapshot.movie_nodes()`: a node that
   names `tmdb_movie:<id>`), preferring a `mal:` node over an `anilist:` one. The MAL
   entry must then name the title and be the kind the page states (a `movie` page is
   never given a TV entry). Exactly one identity must survive: two is `ambiguous`,
   none keeps the refusal. Measured 2026-12-09: `Attack on Titan - The Last Attack
   (2024)` -> TMDB film 1333100 -> `mal:59571` 'Shingeki no Kyojin Movie:
   Kanketsu-hen - The Last Attack' (Movie, 2024-11-08), so that folder is a `single`
   now, not a refusal.

A name decides only *which folder* is being talked about, and a title that matches
neither Jikan title is flagged `suspect`.

**MAL is never searched by title.** The configured Jikan instance cannot answer one:
every `/anime?q=` returns HTTP 500 `text index required for $text query` (its MongoDB
has no text index; `?letter=`, `?type=movie&year=2024` fail the same way, measured
2026-12-09), and the public instance is unreachable from this host. So a title may
*rank* a TMDB candidate and the snapshot supplies the id; a search result never
becomes an id.

## Placement: the snapshot's offsets

`state/cache/anibridge/mappings.json` (schema 3.0.3, 21 610 MAL entries) states the
offset directly:

```
"mal:48583": {"tmdb_show:1429:s4": {"1-12": "17-28"}}
```

The card is `tmdb_show:<id>` - one TMDB show is one library tile - the season scope
and target range say where the folder sits inside it. A film is `tmdb_movie:<id>`;
a special sits in `s0`. **One hop only**: a `tvdb_show:*` edge is terminal and names
no library item.

Four shapes occur and all are parsed, because a wrong read moves hundreds of
episodes: an open-ended source or target (`"1156-"`), a comma-separated target
(`"1-15,17-22,24-26"`), a ratio suffix (`"1-3": "1-12|-4"` - four target episodes
per source episode), and `null` (unmapped). A ratio's widths must agree; a `stride`
other than 1 is a placement failure. A width mismatch is recorded as a defect on
the `Piece` and is not raised - it only refuses a tile that needs it.

The file is **pinned** by sha256 (`7d3ab8d4…4aba8e`, zst `e4252a33…b7030`): AniBridge
rewrites its `v3` tag in place, so the URL does not identify the bytes. A run reads
the cached file only; it never depends on `metadata.anibridge.eliasbenb.dev`, and
`--offline` never touches the network at all. `--allow-unpinned` is for a deliberate
dataset change, and the report always prints the digest it used.

## The tile and the fold

Every release the snapshot places in one `tmdb_show` is **one tile**. The earliest
release is the tile's root; every other release carries `merge_into` naming the
folder it continues, so its episodes are planned into the root's tile and its own
library entry disappears. A release that reaches a different `tmdb_show` is a
different tile: Dragon Ball, DBZ, DBGT, DBS and Daima stay five, and a film stays
its own item because the snapshot files it as a `tmdb_movie`.

- The root owns `tvshow.nfo`, which states `<tmdbid>` **and**
  `<displayorder>aired</displayorder>`. Jellyfin needs the id because these titles
  miss its search, and the order because a stored `absolute` is never cleared by an
  absent element (`AGENTS.md`, "Jellyfin's `DisplayOrder` is sticky").
- A merged folder writes **no** `tvshow.nfo` (two files describing one tile would
  race), but both describe the same seasons, so `season.nfo` carries the **tile-wide**
  range from `derived.tile_windows` - `Season 04` says episodes 1-30 whether the
  folder that owns the folder wrote it or its sibling did.
- `mediaforge/fold_completion.py` removes the clone entry a fold displaced: the
  entry must be a symbolic link whose target the ledger tracks, the row must now
  name a *different* target, and that target must exist. It runs after a sync's
  writes and in `sweep`, because a scoped `sync --only` writes one title and leaves
  the displaced entries outside its write set - no row names them afterwards, so
  neither `plan` nor a full sync ever shows them again.

## Verification, and the two fallbacks

Every placement is verified against the air dates: the folder's first episode must
land on a TMDB episode whose air date equals MAL's `aired_from` within
`TOLERANCE_DAYS = 3`, or the placement is refused. Two shapes cannot be checked that
way and say so in their evidence field:

- `ordinal` - Fairy Tail's `tvdb_show:114801` groups several TMDB shows; the
  placement is the folder's ordinal within the shared TVDB show, checked at both
  ends against the MAL window.
- `continuation` - a season TMDB flattened away, placed by the season that follows
  it (`_continuation_window`), which is what keeps My Hero Academia Vigilantes one
  26-episode tile instead of refusing it.

**`refused` versus `note`.** A refusal is a folder the run will not place: no
identity, no snapshot edge it needs, a window the snapshot's widths contradict, or
two folders claiming one window. A `note` is an observation that costs nothing - a
MAL count that disagrees with the files on a show that appears nowhere else. No
folder refuses today: the one that did, `Attack on Titan - The Last Attack (2024)`,
is resolved by the title chain above.

A refusal that is *understood survives* in a reviewed list,
`plugins/anime_refusals.json` (`{folder, reason}`), read by
`mediaforge/expectations.py`. A listed folder keeps its refusal printed on every run
with that reason and keeps `--check` green. An unlisted refusal, a listed folder whose
reason changed, and a listed folder that **no longer** refuses (a stale line) are all
red: the list must describe the run. The printed `detail` carries the run's evidence -
what the title search answered - while the reviewed claim is the stable `Row.reason`,
so a better search sentence never silently stops matching the entry.

## Specials appended to the end of a season

TMDB files a finale special in `Season 00`. The library puts a **main-chain** one at
the end of the season it continues, because that is where the story puts it (Kyros,
2026-12-09: *"i'd prefer the final chapters to come at the end since they're part
main of the lore"*). The rule, in `anime_layout._append_chain`:

1. The folder's MAL entry must sit on the show's main chain - a sequel or prequel of
   an entry already placed - and its snapshot target must be `tmdb_show:<id>:s0`.
2. Its target episode is `last + k` after the final episode of the season holding
   the predecessor, so Attack on Titan's two Final Chapters become `S04E29` and
   `S04E30` of a 30-episode season (`25/12/22/30`; the show reads 89).
3. The junction is a **position**, not a renumber: TMDB's `S0E36`/`S0E37` stay
   TMDB's, the predecessor must be the season's final member, and the appended block
   must reach the show's own episode total (`max(base + files) == show.total`).
4. A non-chain `s0` - Chibi Theater shorts, an OVA, an omnibus - **stays in
   Specials**, and the report says why. A chain `s0` placed where one of the
   conditions fails is a refusal, not a placement: no TMDB `s0` row, no title, no
   room in the season, or a mismatched air date all refuse.
5. A title MAL files once and AniList twice has no relation to follow, so
   `_block_predecessor` appends the second half after the first when its target is
   exactly one past an already-appended episode of the same show. Every check above
   still applies.

## The season-0 trap: TVDB and TMDb disagree

**A Season 0 episode number must never be carried between the two providers as if it
identified the same episode.** Measured in the snapshot: `tvdb_show:267440`'s s0
episodes 36-37 are TMDB's s0 **33-34** (a different pair - `mal:49627`), while the
Final Chapters are TMDB's s0 **36-37**. Attack on Titan's Final Chapters are therefore

| part | TMDB | TVDB |
|---|---|---|
| Special 1 | show 1429, s0 E36 (episode id 4271770) | s4 E29 (episode id 9564553) |
| Special 2 | show 1429, s0 E37 (4271771) | s4 E30 (9644229) |

Each number is resolved through **that folder's own edge** - `mal:51535` gives
`tmdb_show:1429:s0 {"1": "36"}` and `tvdb_show:267440:s4 {"1-2": "29-30"}` - so both
are wanted, and neither is 33 or 34. Any code that derives an id by looking up "the
same s0 number" in the other provider is the bug; `tests/test_anime_layout.py` plants
that decoy and asserts the appended rows still carry 9564553/9644229 and
4271770/4271771.

TVDB episode ids are the one thing no source this tool reads can answer, so they live
in a measured snapshot, `plugins/anime_specials.json` (`{tvdb_show, season, episode,
id}`), read at generation time. A missing row costs that episode its TVDB id and
nothing else - the placement never depends on the file.

The appended episode's `.nfo` carries **both** ids, plus real title, plot, air date
and runtime, TVDB first: whichever provider is ever switched on finds the episode.
`EnableInternetProviders` stays off on every library and TheTVDB is in no
`MetadataFetcherOrder`; the NFO is the metadata.

## The record

```json
{"folder": "Haikyu!! 4 Part 2 (2020)", "mal": 40776, "anilist": null, "tmdb": 60863,
 "base": 73, "files": 12, "seasons": [[1, 25], [2, 25], [3, 10], [4, 25]],
 "specials": [], "merge_into": "Haikyu!! 4 (2020)", "evidence": "snapshot",
 "appended": [], "facts_source": "jikan-edge", "facts_fetched_at": "2026-12-09"}
```

- `base` - how many of that show's episodes aired before this folder's first file;
  `files` - how many ordinary files it holds. The folder covers those positions.
- `seasons` - the provider's own sizes in air order. `place(73)` walks 25+25+10 = 60,
  so position 73 is season 4 episode 14.
- `appended` - `{season, episode, title, plot, aired, runtime, tmdb, tvdb}` for a
  special the rule above moved into a season.
- `specials` - labels deliberately not derived; the streamer plugin files them as
  `Season 00` and never renumbers them.

Placement is by **position**, not by the file's own label, because a folder the
provider split off restarts its labels at 1 while the numbering it belongs to does
not. `DerivedError` refuses the whole file by name: a folder listed twice, a window
running past the listed seasons, a season below 1, an `appended` row that collides
with one.

### The film

A film has no season window to state, so it earns no entry - and a folder with no
entry keeps the season layout, which a mixed Jellyfin library reads as a *Series*
even though the item is a film (`docs/anime-mixed-library.md`). It is named in the
document's `films` list instead, where the id is also the evidence:

```json
"films": [{"folder": "Attack on Titan - The Last Attack (2024)", "tmdb": 1333100}]
```

Both halves of the rule are needed: the folder holds **one** ordinary file, and the
snapshot files it as **exactly one** `tmdb_movie` and in no season of any show. An
arc a compilation film shares a name with names a `tmdb_show` edge too, and two
film ids name no single item; both stay as they are. No film is an empty list, and
a document written before this has no key at all - `naming.films.parse` reads both.
The plan lays such a folder out with `naming.movie_layout("anime", ...)`, its
`movie.nfo` carrying `<tmdbid>`, and `planner` prunes the tile's stale
`tvshow.nfo`.

## The command

```
.venv\Scripts\python.exe -m mediaforge anime-layout --offline --report <path>
```

`--check` writes nothing and exits 1 when the document differs from what the run
derives, or when a refusal is not in the reviewed list (unlisted, another reason, or
stale - see *`refused` versus `note`*). `--expectations` names another list. A second
run on unchanged inputs rewrites the same bytes and reports `(already current)`; that
is the idempotence the tests hold. `--out`, `--source`, `--library`, `--snapshot`,
`--specials` exist for a scoped or alternative run.

**Traffic rules.** MAL/Jikan is not in the repo's governed fetch pool: a plain
retrying client with its own polite limit, `Retry-After` honoured, and an on-disk
cache keyed by MAL id, so a re-run costs nothing. `--offline` (or `MF_OFFLINE=1`) is
enforced for TMDB as well as Jikan: a payload missing from `state/cache/tmdb/` is a
named error, not a fetch. Parse the raw JSON string, never a
deserialized object: every source answers `"2023-04-09"` or
`"2023-04-09T00:00:00+00:00"`, and a PowerShell `ConvertFrom-Json` turns the ISO
string into a `[datetime]` printed in local format, which reads like a source
difference and is not one.

## Applying it

`plan --only "<title folder>"` and `sync --only ... --apply` plan and write that
folder alone: the other sources report `unchanged` without scanning their trees, the
run requests no library refresh, and a name that matches no folder is an error. Then
a full `sync --apply` settles the rest, and `fold_completion` removes the entries a
scoped fold displaced. `verify` and a dry `plan` must both end clean.

The fold landed on **2026-12-09**: 38 entries in 9 tiles, one tile per show, every
part tile gone. Attack on Titan is the end-to-end proof - 89 episodes as
`25/12/22/30`, one card, no `Season 00`, and the two Final Chapters as S04E29/E30
carrying both provider ids and real titles. Artefacts:
`C:\ProgramData\media-forge\proof\2026-12-09-aot-final-chapters\`.

**Undoing a fold is not an nfo edit.** A stored provider id is as sticky as a stored
`DisplayOrder`: removing `<tmdbid>` from `tvshow.nfo` and refreshing leaves
`ProviderIds` exactly where they were. Unpinning means clearing the ids on the item -

```
POST /Items/{id}   with the item's own DTO and "ProviderIds": {}
POST /Items/{id}/Refresh?metadataRefreshMode=FullRefresh
```

- after which the merged folder shows its own episodes again. The DTO, both nfo
  variants and the second-library measurement are in
  `C:\ProgramData\media-forge\proof\2026-12-07-haikyu-4p2\reversibility\`.

## The season folder a renumber empties

Pruning was row-driven: it removed the files and season NFOs the database claimed
and never revisited a season number that no longer exists, so a moved folder kept an
empty `Season 01/season.nfo`. `mediaforge/planner.py::_orphan_season_ops` now prunes
a `season.nfo` and the directory holding nothing else, limited to title folders that
have planned items in the same run. It is a second pass over the plan, not a scan of
the library.

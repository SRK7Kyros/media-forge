# A derived season layout

Where a source folder's season and episode numbers come from when its name is not
the answer: the title's own relation chain and the metadata provider's air dates.
The output is `plugins/anime_derived.json`; the consumer is
`mediaforge/naming/derived.py` and the two plugins' plan branches.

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
partial run (One Piece holds `E0385`-`E1180`, 796 files) alone: re-splitting an
absolute-numbered season layout to match prose is exactly the mistake the record
exists to prevent.

## The record

One entry per source folder, in `plugins/anime_derived.json`:

```json
{"folder": "Haikyu!! 4 Part 2 (2020)", "tmdb": 60863, "base": 73, "files": 12,
 "seasons": [[1, 25], [2, 25], [3, 10], [4, 25]], "specials": []}
```

- `base` - how many of that show's episodes **aired before** this folder's first
  file, i.e. the 0-based position of its first episode in the show's flattened
  episode list, ordered by air date.
- `files` - how many ordinary files the folder holds; the folder covers the
  `files` consecutive positions from `base`.
- `seasons` - the provider's own season sizes in air order. `place(73)` walks
  25+25+10 = 60, so position 73 is season 4 episode 14; the next 12 positions give
  `S04E14`-`S04E25` without a season number being read from any name.
- `specials` - labels deliberately not derived. A special is filed as `Season 00`
  by the streamer plugin (`SP01`), never renumbered.

Placement is by **position**, not by the file's own label, because a folder the
provider split off restarts its labels at 1 while the numbering it belongs to does
not. The record is validated on load (`DerivedError`) and a folder listed twice, a
window running past the listed seasons, or a season below 1 refuses the whole file
by name.

The layout is *data*, never a live lookup: the pipeline has no network access and a
rerun must be deterministic. Each entry carries `mal`, `root_mal`, `chain`,
`mode`, `facts_source` and `facts_fetched_at` so a future agent can see where the
numbers came from without re-deriving them.

## How a record is derived

1. **Which MAL entry a folder is.** `cache/library.json` (streaming-community's
   `cache/`) keys `animeunity/<folder>` and its `episodes[i][2]` holds the folder
   URL, which carries `anime.mal_id`. No name guessing anywhere.
2. **Reach the root show.** `GET {MAL_JIKAN_BASE}/anime/{id}/relations` and follow
   `prequel` / `sequel` / `parent` / `side story` links to the entry that has no
   parent. `Haikyu!! 4 Part 2` (40776) -> 38883 -> 32935 -> 28891 ->
   **20583** (`Haikyu!!`), three hops and a fourth for the OVA.
3. **Find the provider entry.** TMDB search on the root's title and first air year;
   one show, `tmdb=60863`.
4. **Its seasons and their air dates.** `GET /tv/{tmdb}/season/{n}` for every
   season; the sizes are the flattened list.
5. **The window.** The MAL entry's `aired.from` / `aired.to` and `episodes` say how
   many episodes it holds; the number of the show's episodes that aired before its
   `aired.from` is `base`. `files` is what the folder actually holds, and the two
   must agree - `base + files` must land inside the seasons, or the record is
   refused.
6. Write the entry, keep `facts_source` (`jikan-edge` or `mal-html`) and
   `facts_fetched_at`.

**Traffic rules.** MAL/Jikan is not under the repo's governed fetch pool and must
not go through it: a plain retrying client with its own polite limit (one request
per second, `Retry-After` honoured) and an on-disk cache keyed by MAL id, so a
re-run costs nothing. `docs/rate-ceiling.md` in streaming-community is about the
provider hosts, not this one.

**Parse the raw JSON string, never a deserialized object.** Every source answers
`"2023-04-09"` or `"2023-04-09T00:00:00+00:00"`; a `ConvertFrom-Json` in
PowerShell turns the ISO string into a `[datetime]` and prints it in local format,
which reads like a source difference and is not one. Keep the `1950..now+3` year
bound on whatever is parsed: it is what catches a mis-sliced field.

## What the plugins do with it

`plugins/animeunity.py::_derived_records` and
`plugins/streaming_community.py::_anime_items(record=...)` take the record branch
when `find(records, folder)` hits:

- episodes are placed by `record.place(index)` over the ordinary files only
  (`span.start >= 1`; label 0 and specials stay where they were);
- the season folders and their `season.nfo` files come from `record.season_range`;
- `tvshow.nfo` carries `<tmdbid>` **and** `<displayorder>aired</displayorder>` -
  only for a title with a record. Jellyfin needs the id because these titles miss
  its search, and the order because a stored `absolute` is never cleared by an
  absent element (see `AGENTS.md`, "Jellyfin's `DisplayOrder` is sticky").
- `MF_ANIME_DERIVED` points at another document (unset or empty means the shipped
  `plugins/anime_derived.json`). Removing a record, not an empty path, is how a
  folder returns to the pre-record behaviour.

Every other title's `tvshow.nfo` stays byte-identical: the pin is emitted by the
gate, not unconditionally, because a library-wide tag change would refresh titles
nobody asked about and make the change unattributable.

## What a pin does, and how to undo it

**The pin is opt-in per record and off by default.** A derived record states a
season layout; merging a folder into its show is a separate decision, so
`<tmdbid>` is emitted only when the record carries `"pin": true`
(`DerivedRecord.pinned_tmdb`). The shipped Haikyu record has no flag, so a sync of
it renumbers to `S04E14`-`E25` and leaves `tvshow.nfo` alone - the same shape
"keep the folders, blank tiles" needs, which makes that option a flag rather than
a rollback. The guard is proved by the file, not the plan: with the flag absent,
two `sync --only "Haikyu!! 4 Part 2 (2020)" --apply` runs leave `tvshow.nfo` at
sha256 `0a5ce611590aca7bf6152c857053224be7e1640de8442b6504d69a9db4daba27` and an
unchanged mtime, and `tests/test_derived.py` asserts the rendered bytes and that
digest.

A pin **merges**, it does not label. Two source folders that resolve to one show
become one show under two names: both tiles list the same season item ids, and a
season container answers with both folders' files - season 4 of Haikyu!! reads 25
episodes (13 from the first folder's `Season 04`, 12 from the part's), which is
also TMDB's own count because the two folders are the two cours of that season.
The two tiles therefore show one programme twice; a library with one tile per show
needs the fold, not a tag. Pinning only the folder that owns season 1 is worse
than a blank tile: the show's later seasons then answer the provider's count, so
every part episode becomes an **invented episode** - a row with a title, a plot
and no file.

Undoing it is not an nfo edit. **A stored provider id is as sticky as a stored
`DisplayOrder`**: removing `<tmdbid>` from `tvshow.nfo` and refreshing leaves
`ProviderIds` exactly where they were (measured: 85 items, 4 seasons, unchanged).
Unpinning means clearing the ids on the item -

```
POST /Items/{id}   with the item's own DTO and "ProviderIds": {}
POST /Items/{id}/Refresh?metadataRefreshMode=FullRefresh
```

after which the part shows its 12 episodes and the mother's own season-4 container
returns with its 13. Setting the ids back and refreshing restores the merge.
Putting the folder in a **second library does not isolate it**: Jellyfin keys an
item by its path, logs `Found duplicate path`, and the new library's only item is
the already-existing season container, still holding both folders' 25. The
measurements, the DTO and both nfo variants are in
`C:\ProgramData\media-forge\proof\2026-12-07-haikyu-4p2\reversibility\`.

## The season folder a renumber empties

Pruning was row-driven: it removed the files and season NFOs the database claimed
and never revisited a season number that no longer exists, so `Haikyu!! 4 Part 2`
kept an empty `Season 01/season.nfo` after its episodes moved to `Season 04`.
`mediaforge/planner.py::_orphan_season_ops` now prunes a `season.nfo` and the
directory holding nothing else, limited to title folders that have planned items in
the same run. It is a second pass over the plan, not a scan of the library.

## Scoping a run to one title

`mediaforge plan --only "<title folder>"` and `mediaforge sync --only ... --apply`
plan and write that title alone: the other sources report `unchanged` without
scanning their trees, the run requests no library refresh (`jellyfin: no library
refresh requested (--only)`), and a name that matches no folder is an error naming
the flag rather than a silent whole-library run. `RunOutcome.scope_matched`
carries the count. This is how a change is proved on one title before a batch.

## What was measured (2026-12-07)

Control - the derived layout must reproduce Jellyfin's current numbering for titles
that already resolve: Attack on Titan 49/49, Haikyu!! 73/73, My Hero Academia
159/159 (+1 special), Demon Slayer 26/26, Solo Leveling 12/12 (+`SP01`). One Piece
**refused**, with its reason, and untouched.

The two defects derive without a hand-written table: `Jujutsu Kaisen 2`'s 23 files
-> `S01E25`-`S01E47`; `Fairy Tail` 175+102 -> `S01`-`S07` and `Fairy Tail Final
Series` 51 -> `S08`. Cost over the whole library, read-only: 819 episodes across 19
items, 391 already correct, 426 would be renamed, 2 specials kept, 0 watched
episodes at risk.

Proved end to end on `Haikyu!! 4 Part 2 (2020)`: 12 files renamed to `S04E14`-
`S04E25`, the series item kept its Jellyfin id, `ProviderIds` gained
`Tmdb 60863` / `Imdb tt3398540` / `Tvdb 278157` and Italian titles arrived for the
episodes from one targeted refresh; a second `sync --apply` reports `unchanged` and
leaves the tree byte-identical. Proof artefacts and the pre-write capture:
`C:\ProgramData\media-forge\proof\2026-12-07-haikyu-4p2\`.

Reservations, measured rather than assumed:

- **Two tiles now show one show.** Pinning the id merges the part folders into that
  TMDB show, so `Haikyu!! (2014)` and `Haikyu!! 4 Part 2` list the same 85 episode
  items (shared ids, one set of files). That is the cost of keeping every folder as
  its own item; a library with one tile per show would need the fold that was
  withdrawn.
- **A rename is a new Jellyfin item id.** The 12 old episode items are gone
  (HTTP 404) and IntroSkipper kept their 23 segment rows and 24 analysed rows as
  orphans; the new items were analysed at 18:48 and produced the same spans to
  0.0 s, including the one episode that already had no credit segment.
- **A phantom season item can survive until the next library scan.** The emptied
  `Season 01` folder is deleted, but Jellyfin's empty season row for it stays until
  a scan removes it; a targeted refresh does not.

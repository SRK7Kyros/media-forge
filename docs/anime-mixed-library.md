# Turning the Anime library into mixed content

Probe measured 2026-12-10 on Jellyfin **12.4.0**. A scratch library (`Anime Mixed Test`,
`D:\Media\JellyfinTest\MixedProbe`, junctions into the real tiles) was created, scanned,
changed, deleted and destroyed; the real `Anime` library was never written to
(its `BaseItems` count read 5 234 before and after, and no row names the scratch root).
Scripts and snapshots: `C:\ProgramData\media-forge\proof\2026-12-10-mixed-library\`.

The destination is decided: **one library, `Anime`, mixed** - the five film tiles become
Movie items beside the series. A second "Anime Film" library was considered and rejected
by Kyros; it is not an alternative here. The scratch library is only a test bench: it
answers whether a mixed library classifies our two folder shapes and whether the change
keeps item ids. What follows is what the conversion costs, not whether to make it.

## 1. Which call flips the Anime library's `CollectionType`?

**Exactly one call can set it, and only on a library that does not exist yet:
`POST /Library/VirtualFolders`.** Everything else is structurally unable to, so the real
library must be **deleted and added again**.

The server's own spec (`/api-docs/openapi.json`, OpenAPI 3.0.4) settles it - of its five
library endpoints only the create call carries a type at all:

| endpoint | parameters / body | carries a type? |
|---|---|---|
| `POST /Library/VirtualFolders` | `name`, `collectionType` (enum incl. **`mixed`**), `paths`, `refreshLibrary`; body `AddVirtualFolderDto` | **yes** |
| `POST /Library/VirtualFolders/LibraryOptions` | body `UpdateLibraryOptionsDto {Id, LibraryOptions}` | no - `LibraryOptions` has 45 properties, `CollectionType` is not one |
| `POST /Library/VirtualFolders/Name` | `name`, `newName`, `refreshLibrary` | no |
| `POST /Library/VirtualFolders/Paths`, `…/Paths/Update` | `MediaPathDto`, `UpdateMediaPathRequestDto` | no |
| `DELETE /Library/VirtualFolders` | `name`, `refreshLibrary` | no |

`POST /Items/{id}` does take a `BaseItemDto` that has a `CollectionType` property, but its
enum is `unknown, movies, tvshows, music, musicvideos, trailers, homevideos, boxsets,
books, photos, livetv, playlists, folders` - **`mixed` is not a member**, so the value
cannot even be expressed there. That is the 400 below, and it is the structural reason no
in-place update exists.

Measured against the live server, on a scratch library:

| request | answer | stored value afterwards |
|---|---|---|
| `POST /Library/VirtualFolders/LibraryOptions` with `{"Id":…,"LibraryOptions":{"CollectionType":"mixed"}}` | 204 | `tvshows` (unknown key ignored) |
| same, `LibraryOptions` exactly as read (no `CollectionType`) | 204 | `tvshows` |
| `POST /Items/{id}` body with `CollectionType: "mixed"` | **400** - `The JSON value could not be converted to Jellyfin.Data.Enums.CollectionType` | `tvshows` |
| `POST /Items/{id}` body with `CollectionType: ""` / `"folders"` / `"movies"` | 204 | `tvshows` |
| `POST /Library/VirtualFolders?name=<existing>` again, no `collectionType` | 204 | **no-op**: one entry, same `ItemId`, still `tvshows` |
| same again with `collectionType=` (empty) | 204 | **no-op** |

**The conversion, verbatim:**

1. `DELETE /Library/VirtualFolders?name=Anime&refreshLibrary=false` -> **204**, the entry is
   gone (`GET /Library/VirtualFolders` no longer lists it) and its items are deleted.
2. `POST /Library/VirtualFolders?name=Anime&refreshLibrary=false` with body
   `{"LibraryOptions": { …the 45-property object read from the old entry… }}` and **no
   `collectionType` parameter** -> **204**; the entry then reads `CollectionType: null`,
   which is the mixed UI.
3. One library scan.

There is no third step and no shortcut: re-posting the same name answers 204 and changes
nothing, so the delete has to come first.

**The library's options are not lost.** Posted on create, all eleven fields that matter
came back identical to the old library's: `PreferredMetadataLanguage it`,
`MetadataCountryCode IT`, `EnableRealtimeMonitor`, `EnableLUFSScan`, `SaveLocalMetadata`,
`EnableInternetProviders`, `MetadataSavers []`, `LocalMetadataReaderOrder ["Nfo"]`,
`AutomaticRefreshIntervalDays 0`, `EnableAutomaticSeriesGrouping`,
`SeasonZeroDisplayName`. Replaying them is one POST body, not a reconfiguration.

## 2. Do item ids survive a delete-and-add?

**Yes, per item - and only a type change re-ids anything.** Two measurements:

- **The library's own item id survived.** `43ca89546783c59c2a38cc80b6e739ac` both times,
  same name and path, before and after the delete.
- **137 tracked rows: 133 kept their id** across `tvshows` -> delete -> mixed. The only
  changes were the two variants whose *type* changed (a `.mkv` sitting directly in a
  folder: `Series`+`Episode` under `tvshows`, one `Movie` with a new id under mixed).
  Every junctioned real tile - 3 series, 9 seasons, 118 episodes - kept its id.
- **A plain rescan changes nothing**: the mixed library, rescanned after two folders were
  added, kept 135 of 135 ids, 0 type changes.

Consequence for the real conversion: **the library-type change alone re-ids nothing**.
Ids move only where the layout changes, i.e. in the five film tiles, and there because
the item is a different kind of thing.

## 3. What type does each shape get in a mixed library?

Measured on the scratch library (`CollectionType: null`), three shapes coexisting:

| shape | Type | children |
|---|---|---|
| `<Title> (Year)\tvshow.nfo` + `Season 01\<name> - S01E01.mkv` | **Series** | `Season` items, episodes |
| `<Title> (Year)\<Title> (Year).mkv`, one file, no season structure | **Movie** | - (the item *is* the mkv) |
| series with a `Season 00` folder | **Series** | `Season 00` reads `Specials` (`SeasonZeroDisplayName`) |

So the library type decides nothing per tile: **the layout does**. A season-shaped film
tile stays a Series even inside a mixed library - that was measured with the real
`Haikyu!! Movie - The Dumpster Battle (2024)` tile junctioned in.

## 4. What must media-forge write for a film tile to become a Movie?

Five variants, one library, one scan:

| variant | shape | Type |
|---|---|---|
| bare | `<title>.mkv` at the tile root, no NFO | **Movie** (identified by name: `Tmdb 1012201`) |
| movie-nfo | `<title>.mkv` + `movie.nfo` with `<tmdbid>` | **Movie**, `Tmdb 1333100` from the NFO |
| tvshow trap | `<title>.mkv` + `tvshow.nfo` | **Series** |
| nested | `Season 01\<name> - S01E01.mkv` + `movie.nfo` at the root | **Series** |
| episode-named | `<name> - S01E01.mkv` at the root + `movie.nfo` | **Movie** |

Minimum: **the video file directly in the tile folder, with no `tvshow.nfo` and no
`Season NN` folder.** The filename is not decisive (an `S01E01` name is still a Movie when
a `movie.nfo` sits beside it); a `tvshow.nfo` or a season folder is. `<tmdbid>` inside
`movie.nfo` is what pins the identity, and it is read.

`mediaforge/naming/movie_layout` already emits exactly that shape, and the Movies library
already uses it (`D:\Media\Jellyfin\Movies\Ant-Man (2015)\` = `.mkv` + `movie.nfo`).

## Cost of the real conversion

Real `Anime` library today: **5 234 items** = 32 Series + 70 Seasons + 5 131 Episodes + the
folder item. Five of the 32 series are the film tiles
(`Attack on Titan - The Last Attack (2024)`, `Blue Lock - Episode Nagi (2024)`,
`Haikyu!! Movie - The Dumpster Battle (2024)`,
`Jujutsu Kaisen - Hidden Inventory_Premature Death (2025)`,
`Attack on Titan - The Roar of Awakening (2018)`), 15 items together.

1. **Items that change id: 15 -> 5.** Each film tile loses its Series, Season and Episode
   item and gains one Movie item: 5 Series + 5 Seasons + 5 Episodes die, 5 Movie ids are
   born. The other **5 219 items keep theirs** (5 131 episodes, 65 seasons, 27 series).
2. **Segment rows orphaned: 0.** The plugin's `introskipper-v2.db` `Segments` holds **0**
   rows on those 15 ids. Jellyfin's own `MediaSegments` holds **3** Outro rows (Type 4) on
   three of the five film episodes (Nagi, Hidden Inventory, Dumpster Battle); Jellyfin
   deletes a segment with its item (`debt.md` N1), so they disappear with the item and
   leave no orphan. No episode anywhere else is touched.
3. **Episodes re-analysed: 0.** Ids survive, so IntroSkipper's rows keep pointing at the
   items they describe. The precedent for the opposite is the 2026-12-08 fold: 426
   re-analyses cost 405 Intro + 414 Outro rows.
4. **What it would cost if the ids did move.** Measured anime throughput from the plugin's
   own row timestamps: 557 items in 76.6 min (**7.3/min**), 176 in 22.1 min (**8.0/min**),
   102 in 10.6 min (**9.7/min**) -> **~8.5 episodes/min**, so 5 131 episodes = **~604 min,
   ~10 h** (range 8.8-11.7 h), and 31.6 h at the slow scoped-pass rate (42 episodes in
   15.4 min). This is the number that does *not* have to be paid.
5. **Library-level:** 2 API calls (delete, create-with-options) and one scan; the item id
   and every library option survive, as measured. Verify the id right after the create and
   re-apply art if it ever changes.
6. **Playstate at risk: none.** `UserData` holds 0 rows for the five film episodes (never
   played, not favourite, no resume point).

## What media-forge has to change

**Shipped 2026-12-10**, except the line marked *(open)*.

- **A film signal.** `anime_layout.derive` already decided it (the `single` row whose reason is
  "MAL type Movie: the snapshot files it as TMDB film N"), so that same decision travels in
  `plugins/anime_derived.json`'s `films` list and `mediaforge/naming/films.py` reads it: a folder
  is a film when it holds **one** video and the snapshot files it as **exactly one** TMDB film
  and in no season of any show. The name decides nothing (three of the five carry no
  `Movie`/`Film`), which is why this is data and not a pattern in `plan`.
  `plugins/streaming_community.py::plan` reads the list and lays the folder out as a movie in
  `anime`; the `animeunity` plugin (a dormant tree shape) has no such rule. Resolved here:
  The Last Attack 1333100, The Roar of Awakening 492999, Episode Nagi 1104844, Dumpster Battle
  1012201, Hidden Inventory_Premature Death 1338799.
- **`naming.movie_layout`** writes the measured winning shape already; the library key is the
  caller's, and the film branch passes `anime`.
- **`naming.movie_spec`** takes an optional `tmdb` and writes `<tmdbid>` beside
  `<sorttitle>`/`<set>`.
- **`planner.build`** prunes the tile's stale `tvshow.nfo` (`_tile_shape_prunes`), symmetric for
  a series tile that finds a stale `movie.nfo`. The `Season 01\*`, `season.nfo`, episode `.nfo`
  and the season directory are already pruned by the moved-from and orphan-season walks, and the
  tile folder survives because it now holds the mkv.
- **`posters`** targets a series item today; after the change its target is a Movie item. *(open)*
- Art is fine in place: 3 of the 5 tiles carry `poster.jpg` at the tile root, which a movie
  folder reads - and the shape prune touches only the two NFOs, never art.

Order that pays one scan: rewrite the five tiles first (under `tvshows` a flat mkv is a
harmless Series with one episode - measured), then convert the library and let its single
scan land 5 Movies + 27 Series.

## The five tiles, rewritten (2026-12-10)

Step 1 is done on the clone; the library is **still `tvshows`** and its conversion is not
part of this change.

- `sync --only "<title>" --apply` per title, 8 ops each: one `LINK_CREATE` at the tile root,
  one `movie.nfo`, one `tvshow.nfo` prune, three `Season 01\*` prunes, the `Season 01`
  directory (pruned) and the tile's own `DIR_PRUNE` (refused: not empty). Unrelated drift
  elsewhere in the library was left alone by scoping to the title.
- Each tile now reads `<Title> (2024)\<Title> (2024).mkv` + `movie.nfo` (`<tmdbid>` 1333100,
  492999, 1104844, 1012201, 1338799), with `poster.jpg` wherever it already was. The
  episodes' `.nfo`, `season.nfo`, `tvshow.nfo` and the `Season 01` folder are gone.
- **The source tree did not move**: for all five folders `D:\Shows\streaming-community\animeunity\<title>`
  has the same entries, sizes and `mtime_ns` before and after.
- **Proved on a mixed library**, not inferred: a scratch `Anime Mixed Test` (created with no
  `collectionType`, so `CollectionType: null`) over junctions to one flipped tile and one
  untouched series tile scanned to 31 items - the film as **Movie** `Tmdb 1338799` (the id
  read from `movie.nfo`) and the series as **Series** `Tmdb 127532` with its 2 seasons and
  26 episodes. Library deleted, folder removed, all 31 ids **404**, 0 items left pointing
  under the scratch root.
- `mediaforge verify`: 5 915 of 5 917 rows healthy; the 2 it flags are the pre-existing
  `Movies\Blade` / `Blade II` collision rows, unrelated to this change.

Scripts and snapshots: `C:\ProgramData\media-forge\proof\2026-12-10-anime-films\`.


## The conversion, as performed on 2026-12-10

Measured end state: library `Anime` is `mixed`, the five film tiles are **Movie**, and the
rest of the library is unchanged - 5 219 of 5 229 item ids carried over, 313 user-data rows
with identical played flags and play counts, 5 032 items with 9 255 segment rows. The ten
ids that did not carry are the five tiles' old `Series` items and the `Episode` items inside
them. Full account and every script: `C:\ProgramData\media-forge\proof\2026-12-10-mixed-flip\`.

Two things this cost, both worth knowing before anyone repeats it:

- **`DELETE /Library/VirtualFolders` does not reset the library's type.** It removes the
  config entry; the `CollectionFolder` item stays in `BaseItems` with the `CollectionType`
  it was created with, and re-creating the entry reuses that same `ItemId`. So the scan keeps
  resolving children by the old type while `GET /Library/VirtualFolders` reports the new one
  - a `tvshows` library re-created as `mixed` kept typing flat film tiles as `Series`, and
  `POST /Library/VirtualFolders` with `collectionType=mixed` did not change it either. The
  fix is `DELETE /Items/{libraryId}` on the stale `CollectionFolder` item, then re-create the
  entry: the next scan resolved the tiles as `Movie`. That item delete does **not** touch the
  media tree (10 352 entries under the clone before and after); deleting the *child* items
  does delete their files, which are the clone's symlinks.
- **A fresh scratch library cannot reproduce this defect.** Seven probes over the same flat
  tile - replayed `LibraryOptions`, `TypeOptions` emptied, a sibling series folder beside it,
  a plain directory and a junction, `collectionType=mixed` and none - all resolved `Movie`.
  Only the real library failed, and only because of the inherited item row. A probe that
  builds its own library therefore proves the *shape*, never the *migration*.
- **The attached rows: one real loss, one measurement artefact.** Right after the item
  delete, a mid-flight read saw `UserData` 1 row and `MediaSegments` 0 for the library. The
  segments were genuinely cascaded away (table 10 600 -> 1 360) and one run of the library's
  Media Segment Scan (`TaskExtractMediaSegments`) re-projected all 9 255 rows in ~40 s from
  the plugin's store, which is keyed by the same path-derived item ids. The user data was
  never lost: the table held 2 263 rows before and after, and the reading was a **join
  artefact** - the pre-flip rows carried undashed ids and the re-created ones carry dashed
  ids (`8DCEAC99-ECFA-...`), so an `ItemId` join matched almost nothing. Every id in the
  database is dashed now (13 458 / 2 263 / 10 537) and the 313 rows match the snapshot one
  for one. Normalise the id on both sides before believing a count, and never act on a
  count taken mid-rebuild.


## Artwork: why the covers have to live in the clone (2026-12-10)

The conversion above deleted the stale `CollectionFolder` item, and that delete took the
library's **artwork with it**: every image Jellyfin holds is a row in `BaseItemImageInfos`
naming a file under its own `metadata/library`, and the row cascades with the item. Measured
the same evening: the Anime library's 5 158 items went to **0** image rows while the Movies
and Shows libraries, never rebuilt, kept 328 and 818 (6 921 rows in total). `ImageTags` was
empty on all 5 223 remaining items, so every tile in the library was blank.

The repair is not a provider refresh - the library deliberately runs
`EnableInternetProviders=false` and `MetadataSavers=[]` - and it cannot be server-side state
either, because a future rebuild would take it away again. It is a **file in the clone**:
Jellyfin's local provider reads one, serves it, re-adopts it on any scan, and no delete of an
item can cascade a file away. The names (measured on 12.4, not guessed - each one became the
`BaseItemImageInfos` row pointing at the clone path):

| where | file | `ImageType` |
|---|---|---|
| `<title>\` | `poster.jpg` | Primary (0) |
| `<title>\` | `backdrop.jpg` | Backdrop (2) |
| `<title>\` | `logo.png` | Logo (4) |
| `<title>\` | `landscape.jpg` | Thumb (5) |
| `Season NN\` | `poster.jpg` | season Primary |
| `Season NN\` | `<video stem>-thumb.jpg` | that episode's Primary |

`mediaforge posters` writes them (and `sync` runs the same pass, `MF_ART_ENABLED`), from a
**mirror** of Jellyfin's own `metadata/library` first - a volume shadow copy is one, keyed by
the same path-derived item id, so it holds the exact image the tile used to show and costs no
quota - then the server's **live** tree (its path taken from `/System/Info`), and TMDB only for
what neither has. The live tree is what closes the residual: an image the server fetched for an
item lives there and nowhere else, so without it that item keeps its art as server state - the
2026-12-10 run left exactly six such rows (five films' `landscape.jpg`, which no snapshot
holds, and one episode's poster) until it was read. One detail of the tree decides the lookup:
it stores every item's Primary as `poster.jpg` whatever the kind, so an episode's folder holds
`poster.jpg` and the clone needs it under `<video stem>-thumb.jpg`; asking the mirror for the
clone's name finds nothing (measured: the first run restored 166 files and reported 5 125
`no-art`, all of them episodes, before the mapping was added).

**An episode no still exists for gets a frame of its own video** (`mediaforge/thumbs.py`, on
under `MF_ART_FRAME_FALLBACK`, `posters --no-frames` for one run). The mirror is asked first and
a still always wins; only when it answers nothing is ffmpeg asked for one frame at
`FRAME_POSITION` (10 % of the runtime), stepped forward through `FRAME_RETRIES` when that frame
is black (`YAVG` < 24) or uniform (`YMAX - YMIN` < 12) - a black or flat tile is refused, never
written. The frame thumb is stamped with a JPEG `COM` marker (`media-forge frame`), so the next
run knows it is a fallback and re-asks the mirror for a still, while a real still on disk is
never touched. TMDb contributes no episode stills here: measured 2026-12-10, the four largest
gaps (Dragon Ball Z, Yu-Gi-Oh! 5D's, Yu-Gi-Oh! Sevens, Detective Conan) have no usable still for
that era and no derived record to map a TMDb season onto, which is why the frame is taken from
the episode itself instead of guessed from a provider.

Measured 2026-12-10, one backfill pass over the Anime library: **463** thumbs written
(**14 899 160 B**, mean 32 180 B), median **0.40 s** per frame (mean 0.50 s, worst 5.6 s
where four positions were refused), **0** episodes refused a frame; the **4,663** thumbs
that already existed stayed byte-identical (SHA256, 0 changed, 0 removed) and all 463 new
files carry the marker. A second pass wrote **0** (`5126 kept`, 6.7 s) and a snapshot of
every one of the clone's **15,768** entries differed in nothing, so an existing frame is
not re-cut; a deleted frame thumb comes back byte-identical, since the position is a
fraction of the runtime and not a guess. Evidence:
`C:\ProgramData\media-forge\proof\2026-12-10-frame-thumbs\`.

End state on 2026-12-10, after the library's image refresh: **4 856 files** under
`D:\Media\Jellyfin\Anime` and **4 856** `BaseItemImageInfos` rows naming them, 32/32 titles with
a poster, backdrop, logo and landscape, 65/65 seasons with their own, 4 663/5 126 episode
thumbnails - and **no** image row for the 5 223 anime items naming a path outside the clone.
16 of the files are TMDB's (the five films' poster, backdrop and logo, and one season poster:
Fairy Tail: 100 Years Quest's `Specials`, the only season folder the shadow lacks), 6 are the
live tree's (those films' landscapes and Yu-Gi-Oh! GX `S01E126`'s poster), the rest the shadow
copies'. A second run writes nothing, and `plan` after it shows no prune: art is never content.

Why the pass writes to the clone and not to Jellyfin's metadata folder: the clone is the tool's
own tree (nothing outside it is written), it is what a rebuild recreates from, and a file there
survives both the item and the library.

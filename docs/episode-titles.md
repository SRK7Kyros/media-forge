# An episode's name, derived from its runtime

A provider labels its videos; TMDB numbers its episodes. When one episode airs as
two videos the two counts drift apart, and a library that names an item after the
label puts the next episode's title on the first half. This document is the rule
`mediaforge/episode_titles.py` applies, the data it derives that from, what it
refuses, and the measurements behind it (Detective Conan, 2026-12-10).

## Who names an episode today

Nobody in this tool, until 2026-12-10. An episode `.nfo` carried `<season>` and
`<episode>` and nothing else, so the displayed name was **Jellyfin's own server
state**, fetched years ago while the library still ran internet providers. The
anime library now runs with `EnableInternetProviders=false` and
`LocalMetadataReaderOrder=[Nfo]` (`root/default/Anime/options.xml`), so that state
survives only until an item is rebuilt - and a rebuild names the item from its
file, which for `Detective Conan (1996) - S01E1266.mkv` is nothing at all.

`<title>` in the clone's episode `.nfo` is therefore the only durable source, and
that is what the pass writes. It is read by any scan, any refresh with
`ReplaceAllMetadata`, and any rebuild with the providers off (measured below).

## The defect

The flat `Season 01` an absolute-numbered anime gets takes its episode number from
the downloader's label. On TMDB, Conan's episode 11 is one 50-minute special
(`Il caso della sonata al chiaro di luna (1/2)`, runtime 50) while the provider
served it as two ~25-minute files at labels 11 and 12:

| label | file | Jellyfin runtime | holds | name a 1:1 mapping gives |
|---|---|---|---|---|
| 11 | `E0011` | 24.7 min | TMDB E11, first half | `(1/2)` ✓ by luck |
| 12 | `E0012` | 26.2 min | TMDB E11, second half | TMDB E12 - **one episode ahead** |
| 13 | `E0013` | 22.8 min | TMDB E12 | TMDB E13 - **one episode ahead** |

Every label after the split is off by one, forever, because the arithmetic never
catches up. The durations are the evidence: a 50-minute episode cannot sit in one
24.7-minute video.

## The rule

Three inputs, all already present, no snapshot:

| question | answered by |
|---|---|
| how many labels does an episode hold | its TMDB `runtime` over the season's **median**, rounded, never more than `MAX_PARTS` (6) |
| which labels does the provider serve | the scan's own label list for that folder |
| what is each half called | TMDB's name, with its own marker advanced - see below |

The walk assigns widths to TMDB episodes in order and must **close** at the
provider's last label (`sum(widths) == max(label)`); a width that the provider
never delivered is demoted to one slot, because a slot no file holds cannot be
numbered. Measured on Conan: 1225 episodes, median 25, widths
1189 x 1 / 26 x 2 / 8 x 4 / 2 x 5 = 1283, one demotion (E1187, whose second half
was never downloaded), width 1282 = the provider's last label.

The marker rules, all TMDB's own data:

| TMDB name | part 2 is named |
|---|---|
| `... (1/2)` | `... (2/2)` |
| `... (3/4)` | `... (4/4)` |
| `... (1-4)` | `... (3)` - the run marker is advanced one label at a time |
| no marker, doubled | both halves become `... (1/2)` / `... (2/2)` - the marker is derived, not invented for one file only |

What one file takes:

- it covers **every** half of a split episode (the provider merged them): the plain
  title, marker stripped (`Il caso della sonata al chiaro di luna`);
- it covers **one** half: that half's name;
- it covers **several episodes** (a merged arc, `E0185-E0188`): the first one's name;
  `<episodenumberend>` already states the rest.

Identity is strict, because a wrong show writes 1154 wrong names: exactly one TMDB
result whose normalised name equals the folder's and whose first-air year equals
the folder's, and exactly one ordinary season. A show TMDB splits into two or nine
seasons is refused - the folder does not say which season its labels number.

The language is the **library's**: `PreferredMetadataLanguage` is `it` and the
overviews are Italian, so names come from TMDB `it-IT`. TMDB leaves its newest
episodes as a placeholder in a language it has not translated (`Episodio 1209`);
a placeholder is not a name, so the fallback language (`en-US`) is asked once for
the whole season and only those episode numbers are taken from it. Measured:
17 of Conan's 1225 (episodes 1209-1225, labels 1266-1282) are named that way, and
an episode no language names stays unnamed rather than placeholdered.

## Where it runs

`Pipeline` builds one `EpisodeTitleService` per process and hands it to every
plugin as `PlanContext.titles`; `plugins/streaming_community.py` asks it only in
the flat absolute-season branch (a mapped show keeps its snapshot layout). The
answer travels into `mediaforge/naming` as `episode_spec(..., title=...)`, which
writes `<title>` after `<episodenumberend>`. So an ordinary `mediaforge sync` -
and therefore the daemon the `MediaForge` task runs - performs it, and no layout,
link or episode number changes.

The TMDB payloads are cached in `state/cache/tmdb-titles/<language>/...` (one
search, one `/tv/{id}`, one season payload per title; a second run costs no
request). `MF_OFFLINE` with a title not in that cache is a refusal, not a fetch.
`MF_EPISODE_TITLES=false` turns the pass off entirely.

## What it refuses

A refusal leaves every NFO of that title exactly as it was and logs the reason
(`episode titles refused for <title> (<year>): <reason>`). Measured on the live
tree the day it landed:

| title | reason |
|---|---|
| `Bleach (2004)` | TMDB lists ordinary seasons [1, 2]; the provider's labels number one and the folder does not say which |
| `Dragon Ball Z (1989)` | TMDB lists ordinary seasons [1..9] (same cause) |
| `Dragon Ball Z Kai (2009)`, `Fairy Tail - 100 Years Quest (2024)`, `Yu-Gi-Oh! Duel Monsters (2000)`, `Yu-Gi-Oh! Sevens (2020)`, `Yu-Gi-Oh! VRAINS (2017)` | 0 TMDB series named ... - the folder's title is the provider's, not TMDB's |
| a season with no runtime | TMDB states no runtime for N of N episodes; a split cannot be derived without it |

The same rule covers the rest: labels that do not close at the provider's width,
an episode number the assignment never reaches, and a title whose cache is absent
while `MF_OFFLINE` is on.

## Proof (2026-12-10)

- **Write**: `mediaforge sync --only "Detective Conan (1996)"` planned and wrote
  exactly the 1154 episode NFOs, 1137 in `it-IT` and 17 through the `en-US`
  fallback; no link, number or season NFO was touched (`nfo_written 1154`, the
  other 5131 files `unchanged`).
- **Regeneration**: every NFO was hashed, every `<title>` line removed (1154 files)
  and the same scoped sync run again: it rewrote 1154 NFOs and all 1155 files
  (1154 episode NFOs, 30 of them runs, plus `season.nfo`) came back
  **byte-identical**. The names come from the data, not from the first run.
- **Reader**, with the server's internet providers still off: one episode
  (`S01E13`, `Kidnapped: Ayumi`) refreshed with
  `MetadataRefreshMode=FullRefresh&ReplaceAllMetadata=true` became
  `Una bambina da salvare`, the NFO's `<title>`, while its 748-character Italian
  overview, its 12 people and its 7.7 rating all survived the refresh. A plain
  refresh (`ReplaceAllMetadata=false`) leaves the stored name alone, which is why
  the proof uses the rebuild's own path.
- The live clone shows the Italian names only after such a refresh: a normal
  `sync` writes the NFO and does not rewrite server state, so 1153 episodes keep
  their older English names until the next rebuild or an explicit full refresh.
- **Whole tree**: the pass is not Conan-specific. On the same day ten flat titles
  aligned - Detective Conan 1154 episode NFOs, Dragon Ball 153, Dragon Ball GT 64,
  Dragon Ball Daima 20, Dragon Ball Super 131, Yu-Gi-Oh! (1998) 27, 5D's 154,
  Arc-V 148, GX 180, Zexal 146 (2177 in all) - and a full `sync` straight after
  planned nothing for that root (`unchanged`), so the write is idempotent.

Artefacts: `C:\ProgramData\media-forge\proof\2026-12-10-conan-episode-titles\`.

## Tests

`tests/test_episode_titles.py` pins each rule by name: the motivating split, a
merged file that keeps the plain title, the no-marker case, `(3/4)`, the run
marker, the placeholder and its fallback language, the four refusals, the
demotion, a file spanning two episodes, a sync that writes `<title>` and leaves
the layout alone, regeneration by deletion, and a refused title that keeps its
NFOs nameless.

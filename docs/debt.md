# Debt ledger

Every residual risk and piece of known debt in this project, with its current
status. Each row is measured, and the row says what would close it.

Statuses:

- **OPEN** - still true today. The row says what would close it.
- **CLOSED** - the behaviour changed or the subject was deleted; the closing note
  names the commit or the surviving test.
- **DELIBERATE** - a decision, not a defect. Do not "fix" it without changing the
  decision first.
- **NOTE** - a fact worth knowing; nothing to fix.

## Open

**D1 - the IntroSkipper store keeps segment rows for items that no longer exist.**
Measured 2026-12-09 after the anime fold (`5d93e75`): `introskipper-v2.db`
`Segments` holds **780 rows over 402 item ids** that answer 404 from Jellyfin
(382 Intro + 398 Outro). 401 of those ids are pre-fold anime episodes (378
relinked by the fold, 27 renumbered by the BLUE LOCK/Vigilantes season move), the
last is D2. They are inert - no item reads them - but nothing purges them, and 28
such ids already existed before the fold, so this is the plugin's steady state,
not fold damage. Provenance: the old ids' rows were produced by an earlier
automatic pass, so they are not ours to edit by hand; the plugin has no delete
path for a removed item. **Closed by** the plugin garbage-collecting rows whose
item is gone, or by a maintenance call the plugin itself offers. Not by a hand
`DELETE`, which is the same rewrite as re-keying a row that D3 refuses.
Command: `fold_verify5.py`, `lost_outro_probe.py` in
`C:\ProgramData\media-forge\proof\2026-12-08-tile-identity\`.

**D2 - one segment row pair names an item that never existed here.**
`4b4800690a4c5ea431b935c140f7cc4b` carries **2 Outro rows**, both written
2026-12-09 14:11:19, and has no `BaseItems` row in `jellyfin.db` and answers 404.
It is not one of the fold's old ids, so it was never an anime episode of ours;
an analysis wrote two Outro candidates for an item that was deleted underneath it
(the same window in which the fold was re-creating items). **Closed by** D1's
mechanism, or by the plugin skipping a write whose item is gone.

## Closed

**D3 - CLOSED 2026-12-09: 42 episodes had an Intro and no Outro, cut off mid-pass.**
`Fairy Tail (2009)` S02 E34-E48 (15) and S03 E28-S54 (27). The plugin looked at every
one: all 426 episodes the fold re-created got an Intro fingerprint and then a credits
fingerprint over the episode's last ~450 s (`Fingerprinting [986, 1436]`, window start
985.9-1013.6 s), and the whole day's log carries **zero** `IntroSkipper` ERR/WRN lines.
The 42 entered that credits stage in one burst, **15:50:17-15:54:55**, where the stage
takes **7 m 34 s - 9 m 49 s** end to end (n=62, p50 8 m 50 s; the two of the 42 that got
further took 579 s and 533 s), so all were still inside it when Jellyfin logged
`Sending shutdown notifications` at **16:00:03.576** and disposed the plugin 0.46 s
later. Two logged the stage's next line, `KeyframePage scan`, at 15:59:56.949 and
**16:00:03.654 - 78 ms after** the notification; the other 40 logged nothing more.
**None reached `BlackInterval scan`**, the step that turns a window into a segment and
that **380 of the other 384** reach. After the restart (plugin reloaded 16:00:14.621) no
stage line for any of the 426 appears again, so nothing resumed. One cut, not a detector
verdict: the same plugin wrote the Outro for all 42 the day before, on the same files
(old rows `CreatedAt` 2026-12-08), and `ReanalyzeSettledSeasons=false` means it would
never retry on its own. **Closed by** running the plugin's own scoped pass to completion
on 2026-12-09, with the user's word: `POST /Intros/ScanSeason` for S02 at **17:45:51**
and S03 at **17:52:50** (`ManualScan` passes), the last verdict
`CreditsPass: Found credits` for S03E54 at **18:01:17.910**, and
`Sending shutdown notifications` only at **18:02:35.927** - the pass had finished 78 s
earlier, so this run was not cut and the season is not half-written. Read from both
stores: **42/42** now carry an Outro (spans 1336.6-1437.0), the 60 that already had one
are **unchanged** (0 spans changed, 0 lost), no row vanished, Intro spans unchanged;
`Segments` holds **102 Intro + 102 Outro, all `State=0`** (0 suppressed),
`MediaSegments` **204 served rows, 2 per episode**, and no episode carries fewer than two
kinds. The cause is confirmed as the 12-08 cut, not detector non-determinism. Re-keying
the surviving old rows onto the new ids stays refused (D1). Evidence: `fairy-after.json`,
`fairy-delta.txt`, `fairy-store-state.txt`, `jf-served.txt`, `store-totals.txt`,
`n2-store-shape.txt` and the snapshot/delta scripts in
`C:\ProgramData\media-forge\proof\2026-12-08-tile-identity\`.

**N3 - CLOSED 2026-12-10: episode thumbnails had only an expiring source.**
`MF_ART_MIRROR` points at Jellyfin's `metadata/library` inside two volume shadow
copies, which expire. `posters._episode` never asks TMDb - an episode thumb is
mirror-only - so before the frame fallback an episode whose `*-thumb.jpg` was missing
could only be restored from a snapshot that still held it. Measured 2026-12-10: the
clone held **4,663** episode thumbs and **463** anime episodes had none (`posters
--library anime --dry-run` -> `4760 kept, 463 no-art`, exit 1, every one of the 463 an
episode). The server's live `metadata/library` covered none of them either: it stores
every item's image as `poster.jpg`, which `posters` does read for an episode, and it
held no image at all for those 463. Shadow copy **2 was already gone**; copy **5**
(10/12/2026 01:52, 5,606 image files) was the only live one, and copy 3 (5203 images)
is what follows it. A missing mirror root is not a failure - a run with every root
pointing at a nonexistent path completes, keeps what already holds art, and classifies
the gap as before.

**CLOSED by** the frame fallback (`mediaforge/thumbs.py`, `MF_ART_FRAME_FALLBACK`): an
episode no still exists for is given one frame of its own video, so a missing thumb is
re-cut from the episode itself and a *new* episode no longer arrives blank. Measured on
the backfill (`posters --library anime --skip titles --skip seasons`): **463** thumbs
written, **14 899 160 B** (mean 32 180 B), median **0.40 s** per frame, **0** episodes
refused a frame. The **4,663** thumbs that already existed stayed byte-identical
(SHA256, 0 changed, 0 removed); all 463 new files carry the `media-forge frame` `COM`
marker. A second full pass wrote **0** (`5126 kept`, 6.7 s) and a snapshot of all
**15,768** entries in the clone differed in **0**; the daemon's own pass the same day
reported `art: 5223 item(s) hold their covers in the clone, 0 written this run`. A new
episode item (scan 3.1 s after the refresh) got its frame in one pass
(`1 wrote (1 from frame)`, 141 s of 1,405 s = 10 %, try 1), and a deleted frame thumb
came back **byte-identical** from the same pass. Residue: the exact image the server
used to serve is not recoverable once every snapshot expires - the tile then shows a
frame, and only a snapshot that still holds the still can replace it. And because the
art pass takes its targets from the server's item list and runs before the library
refresh, an episode gets its frame on the first pass *after* the server has scanned it.
Surviving tests: `tests/test_thumbs.py`, and `tests/test_posters.py` (frame written,
still beats frame, no re-cut on a second run, still replaces frame, refusal leaves the
tile blank). Evidence: `C:\ProgramData\media-forge\proof\2026-12-10-frame-thumbs\`.

## Note

**N1 - the two segment stores disagree on garbage, by design.**
`jellyfin.db` `MediaSegments` held **0** orphan item ids on 2026-12-09: Jellyfin
deletes a segment with its item. `introskipper-v2.db` keeps its rows, so D1 and D2
are the plugin's alone. A reader comparing the two will see `MediaSegments` one row
short per deleted item and should not read that as data loss on the Jellyfin side.

**N2 - `AnalyzedItems` is not a per-pass ledger.** It holds at most one row per
`(ItemId, Type)`, and its presence does not track a segment. Store-wide on 2026-12-09,
after D3's rescan: **880 items hold a `Type=1` row and no Outro segment**, and 0 hold an
Outro segment and no `Type=1` row. The Fairy Tail pair is the clearest case: before that
rescan its 102 episodes held **102 `Type=0` and zero `Type=1`** while 60 had an Outro,
and after it 102 of each - the rows moved with the pass, not with the segments. Use it to
ask "was this item ever analysed for this kind", never "did the last pass succeed" -
`AnalyzedItems 426/426` was read that way once and was wrong (2026-12-09).

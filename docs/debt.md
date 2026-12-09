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

**D3 - 42 episodes have an Intro and no Outro, cut off mid-pass and never retried.**
`Fairy Tail (2009)` S02 E34-E48 (15) and S03 E28-S54 (27). The plugin did look at every
one: all 426 episodes the fold re-created got an Intro fingerprint and then a credits
fingerprint over the episode's last ~450 s (`Fingerprinting [986, 1436]`, window start
985.9-1013.6 s), and the whole day's log carries **zero** `IntroSkipper` ERR/WRN lines.
The 42 enter that credits stage in one burst,
**15:50:17-15:54:55**, and in that same batch the stage takes **7 m 34 s - 9 m 49 s**
end to end (n=62, p50 8 m 50 s; the two of the 42 that got further took 579 s and 533 s),
so all of them were still inside it when Jellyfin logged `Sending shutdown
notifications` at **16:00:03.576** and disposed the plugin 0.46 s later. Two of the 42
logged the stage's next line, `KeyframePage scan`, at 15:59:56.949 and **16:00:03.654 -
78 ms after** the shutdown notification; the other 40 logged nothing more. **None of the
42 reaches `BlackInterval scan`**, the step that turns a window into a segment and that
**380 of the other 384** do reach (of those 380, 8 still end up with no segment, and one
episode holds a segment without ever logging that line). After the restart (plugin
reloaded 16:00:14.621) no stage line for any of the 426 appears again, so nothing resumed.
So this is one cut, not a detector verdict: not a threshold rejection (no candidate was
ever measured), not a crash, and not "the instrument cannot do this series" - the same
plugin wrote the Outro for all 42 the day before, on the same files (old rows
`CreatedAt` 2026-12-08). It is not re-run either: `IntroSkipper.xml` ships
`ReanalyzeSettledSeasons=false`, so a settled season is left alone.
Determinism is **untested, and testable**: the plugin exposes its own scoped pass,
`POST /Intros/ScanSeason/{SeriesId}/{SeasonId}` (`operationId` `ScanSeason`, 202
accepted) with `GET /Intros/ScanStatus/{SeasonId}` for progress, and this host's key is
authorised for both (the GET answers `{isRunning:false,isQueued:false,failed:false}` for
S02 and S03); both seasons carry `AnalyzerActions` all `Default`, so no per-season
override suppresses credits either. A season scan covers 102 episodes rather than the 42
and may rewrite the 60 Outro rows those two seasons already hold, which is why it was not
fired unasked. **Closed by** that scan running to completion: if the 42 come back
populated this row's cause is confirmed and the rows are the plugin's own; if they come
back empty on a pass allowed to finish, it is detector non-determinism and belongs here as
such. Re-keying the surviving old rows onto the new ids stays refused (D1).
Reported as a named gap, not patched. Commands: `lost_outro_stage.py`,
`lost_outro_when.py`, `lost_outro_summary.py`, `lost_outro_cutoff.py`,
`lost_outro_recheck_probe.py`, outputs `lost-outro-*.txt`.

## Note

**N1 - the two segment stores disagree on garbage, by design.**
`jellyfin.db` `MediaSegments` held **0** orphan item ids on 2026-12-09: Jellyfin
deletes a segment with its item. `introskipper-v2.db` keeps its rows, so D1 and D2
are the plugin's alone. A reader comparing the two will see `MediaSegments` one row
short per deleted item and should not read that as data loss on the Jellyfin side.

**N2 - `AnalyzedItems` is not a per-pass ledger.** It holds at most one row per
`(ItemId, Type)`, and its presence does not track a segment: of the 426 re-created
episodes, 60 have an Outro segment and no `Type=1` row, and 11 have a `Type=1` row
and no segment. In the two seasons D3 is about it is more absolute still: 102 episodes
hold **102 `Type=0` rows and zero `Type=1` rows**, while 60 of them do have an Outro
segment. Use it to ask "was this item ever analysed for this kind", never "did the last
pass succeed" - `AnalyzedItems 426/426` was read that way once and was wrong
(2026-12-09).

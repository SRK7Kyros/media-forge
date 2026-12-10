"""End-to-end reconciliation against a real NTFS tree: links, NFOs, prune, repoint."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path, PurePath

from mediaforge import fsutil, planner
from mediaforge.config import load_settings
from mediaforge.linker import Linker
from mediaforge.models import MediaFile, PlannedItem, ScanResult, TargetPath
from mediaforge.pipeline import Pipeline, SyncReport
from mediaforge.planner import Planner
from mediaforge.state import LinkRecord, SqliteStateStore

from .conftest import Fixture, build_library, make_env, requires_symlinks, write

pytestmark = requires_symlinks

SHOWS_MCU = Path("MCU 1.1 - Iron Man (2008)") / "MCU 1.1 - Iron Man (2008) 1080p.mkv"
SHOWS_DIAVOLI = Path("Diavoli (2020)")
ANIME_INAZUMA = Path("Inazuma Eleven (ITA) (2008)")


def _outcome(report: SyncReport, root_id: str):
    return next(entry for entry in report.roots if entry.root_id == root_id)


def test_first_sync_creates_symlinks_and_nfos(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    report = pipe.sync(trigger="test")
    assert report.ok

    movies = library.clone / "Movies"
    shows = library.clone / "Shows"
    anime = library.clone / "Anime"

    iron_man = movies / "Iron Man (2008)" / "Iron Man (2008).mkv"
    assert iron_man.is_file()
    assert os.path.islink(iron_man)
    assert os.path.samefile(iron_man, library.source("shows") / SHOWS_MCU)
    nfo = (movies / "Iron Man (2008)" / "movie.nfo").read_text(encoding="utf-8")
    assert "<sorttitle>MCU 01.01</sorttitle>" in nfo
    assert "<set>Marvel Cinematic Universe</set>" in nfo

    episode = shows / "Diavoli (2020)" / "Season 01" / "Diavoli (2020) - S01E01.mkv"
    assert episode.is_file()
    assert (shows / "Diavoli (2020)" / "Season 01" / "Diavoli (2020) - S01E02.mkv").is_file()
    assert not (shows / "Diavoli (2020)" / "tvshow.nfo").exists()

    one_piece = anime / "One Piece (1999)" / "Season 17" / "One Piece (1999) - S17E701.mp4"
    assert one_piece.is_file()
    show_nfo = (anime / "One Piece (1999)" / "tvshow.nfo").read_text(encoding="utf-8")
    assert "<tvshow>" in show_nfo
    assert "displayorder" not in show_nfo
    episode_nfo = anime / "One Piece (1999)" / "Season 17" / "One Piece (1999) - S17E700.nfo"
    assert "<episode>700</episode>" in episode_nfo.read_text(encoding="utf-8")
    inazuma_nfo = (anime / "Inazuma Eleven (2008)" / "tvshow.nfo").read_text(encoding="utf-8")
    assert "<displayorder>absolute</displayorder>" in inazuma_nfo
    assert store.pending_count() == 0
    assert len(store.recent_runs(10)) == len(report.roots)


def test_second_sync_is_unchanged_and_journals_nothing(pipeline) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    runs_before = len(store.recent_runs(10))

    report = pipe.sync(trigger="second")
    assert all(outcome.unchanged for outcome in report.roots)
    assert len(store.recent_runs(10)) == runs_before


def test_deleting_a_source_file_prunes_the_clone_and_the_row(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    source = library.source("anime") / ANIME_INAZUMA / "Inazuma Eleven (ITA) (2008) - 003.mp4"
    target = (
        library.clone
        / "Anime"
        / "Inazuma Eleven (2008)"
        / "Season 01"
        / "Inazuma Eleven (2008) - S01E03.mp4"
    )
    assert target.exists()

    source.unlink()
    report = pipe.sync(trigger="prune")
    assert report.ok
    assert not target.exists()
    assert store.get_link(fsutil.normalise(source)) is None
    rows = [row for row in store.iter_links() if "Inazuma" in row.target_path]
    assert len(rows) == 1


def test_a_whole_deleted_title_removes_its_clone_directories(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    source_dir = library.source("anime") / ANIME_INAZUMA
    for path in source_dir.iterdir():
        path.unlink()
    source_dir.rmdir()

    pipe.sync(trigger="prune")
    assert not (library.clone / "Anime" / "Inazuma Eleven (2008)").exists()
    assert [row for row in store.iter_links() if "Inazuma" in row.target_path] == []


def test_a_vacated_tile_takes_its_covers_with_it(pipeline, library: Fixture) -> None:
    """Art is not content: a tile holding only covers is still an empty tile.

    The four names must all be in ``FOLDER_ART``. A tile that lost its last
    episode but kept ``backdrop.jpg`` would otherwise survive every sweep as a
    ghost, since nothing but the dir prune removes a folder.
    """
    pipe, store = pipeline
    pipe.sync(trigger="first")
    tile = library.clone / "Anime" / "Inazuma Eleven (2008)"
    season = tile / "Season 01"
    for name in planner.FOLDER_ART:
        (tile / name).write_bytes(b"art")
    (season / "poster.jpg").write_bytes(b"art")

    pipe.sync(trigger="keeps")
    assert all((tile / name).is_file() for name in planner.FOLDER_ART), "a live tile keeps its art"
    assert (season / "poster.jpg").is_file()

    source_dir = library.source("anime") / ANIME_INAZUMA
    for path in source_dir.iterdir():
        path.unlink()
    source_dir.rmdir()

    pipe.sync(trigger="prune")
    assert not tile.exists(), "a tile holding only its covers is still empty"


def test_replacing_a_source_file_keeps_the_clone_pointing_at_it(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    source = library.source("shows") / SHOWS_MCU
    target = library.clone / "Movies" / "Iron Man (2008)" / "Iron Man (2008).mkv"
    source.unlink()
    source.write_bytes(b"new-and-longer" * 512)

    pipe.sync(trigger="repoint")
    assert target.read_bytes() == source.read_bytes()
    assert os.path.islink(target)
    assert os.path.samefile(source, target)
    row = store.get_by_target(fsutil.normalise(target))
    assert row is not None and row.status == "done"


def test_a_target_that_moves_is_pruned_once_and_keeps_its_row(tmp_path: Path) -> None:
    """The flat→season flip moves every One Piece link in one run. The prune of
    the old path must not delete the row the same run wrote for the new one."""
    flat = build_library(tmp_path, MF_ANIME_SINGLE_SEASON="true")
    store = SqliteStateStore(flat.state / "mediaforge.db")
    Pipeline(flat.settings, store, Linker(), dry_run=False, plugins=flat.plugins).sync(
        trigger="flat"
    )
    source = flat.anime / "One Piece (ITA) (1999)" / "One Piece (ITA) (1999) - 700.mp4"
    old = (
        flat.clone
        / "Anime"
        / "One Piece (1999)"
        / "Season 01"
        / "One Piece (1999) - S01E700.mp4"
    )
    assert old.is_file()

    env = make_env(
        flat.clone, flat.state, {"shows": flat.shows, "anime": flat.anime}
    )
    mapped = load_settings(tmp_path / "repo", environ=env)
    report = Pipeline(mapped, store, Linker(), dry_run=False, plugins=flat.plugins).sync(
        trigger="mapped"
    )
    assert report.ok

    new = (
        flat.clone
        / "Anime"
        / "One Piece (1999)"
        / "Season 17"
        / "One Piece (1999) - S17E700.mp4"
    )
    assert new.is_file()
    assert not old.exists()
    assert _outcome(report, "anime").plan.counts["pruned"] == 2

    row = store.get_link(fsutil.normalise(source))
    assert row is not None
    assert row.target_path == fsutil.normalise(new)
    store.close()


def test_a_film_flip_keeps_the_tile_and_drops_its_series_shape(tmp_path: Path) -> None:
    """A downloaded film starts life as ``Season 01`` of a one-episode series, which
    a mixed Jellyfin library reads as a *Series*. The flip moves the link to the
    tile root and takes the series-only NFOs and the season folder with it, while
    the tile itself (and the poster in it) stays where it is.
    """
    folder = "Nana Movie (2006)"
    layouts = tmp_path / "anime_derived.json"
    layouts.write_text(json.dumps({"version": 1, "entries": []}), encoding="utf-8")
    library = build_library(
        tmp_path,
        MF_ANIME_DERIVED=str(layouts),
        MF_PLUGIN_OVERRIDE_ANIME="streaming_community",
    )
    source = write(library.anime / folder / f"{folder} - E01 1080p.mkv")
    store = SqliteStateStore(library.state / "mediaforge.db")
    Pipeline(library.settings, store, Linker(), dry_run=False, plugins=library.plugins).sync(
        trigger="series", only=folder
    )

    tile = library.clone / "Anime" / folder
    season = tile / "Season 01" / f"{folder} - S01E01.mkv"
    assert season.is_file()
    assert (tile / "tvshow.nfo").is_file()
    poster = write(tile / "poster.jpg", b"jpeg" * 64)
    before = os.stat(source)

    layouts.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": [],
                "films": [{"folder": folder, "tmdb": 4242}],
            }
        ),
        encoding="utf-8",
    )
    report = Pipeline(
        library.settings, store, Linker(), dry_run=False, plugins=library.plugins
    ).sync(trigger="film", only=folder)
    assert report.ok

    movie = tile / f"{folder}.mkv"
    assert movie.is_file() and os.path.samefile(source, movie)
    assert not season.exists()
    assert not (tile / "Season 01").exists()
    assert not (tile / "tvshow.nfo").exists()
    assert poster.is_file()
    assert "<tmdbid>4242</tmdbid>" in (tile / "movie.nfo").read_text(encoding="utf-8")
    assert (os.stat(source).st_ino, os.stat(source).st_mtime_ns) == (
        before.st_ino,
        before.st_mtime_ns,
    )
    row = store.get_link(fsutil.normalise(source))
    assert row is not None and row.target_path == fsutil.normalise(movie)
    store.close()


def test_an_identical_unclaimed_target_is_adopted_not_rewritten(
    pipeline, library: Fixture
) -> None:
    """A row can go missing while its file stays correct; the file must be claimed
    back instead of being flagged as an orphan forever."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    source = library.source("anime") / ANIME_INAZUMA / "Inazuma Eleven (ITA) (2008) - 001.mp4"
    target = (
        library.clone
        / "Anime"
        / "Inazuma Eleven (2008)"
        / "Season 01"
        / "Inazuma Eleven (2008) - S01E01.mp4"
    )
    before = os.stat(target)
    store.delete_link(fsutil.normalise(source))

    report = pipe.sync(trigger="adopt")
    assert report.ok
    after = os.stat(target)
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
    row = store.get_link(fsutil.normalise(source))
    assert row is not None and row.status == "done"
    assert row.target_path == fsutil.normalise(target)


def test_a_foreign_file_at_a_target_is_never_replaced(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    target = library.clone / "Movies" / "Iron Man (2008)" / "Iron Man (2008).mkv"
    source = library.source("shows") / SHOWS_MCU

    store.delete_link(fsutil.normalise(source))
    target.unlink()
    target.write_bytes(b"not ours")

    report = pipe.sync(trigger="refuse")
    outcome = _outcome(report, "shows")
    assert any("refusing to replace" in error for error in outcome.plan.errors)
    assert target.read_bytes() == b"not ours"


def test_a_deleted_nfo_is_recreated(pipeline, library: Fixture) -> None:
    pipe, _ = pipeline
    pipe.sync(trigger="first")
    nfo_path = library.clone / "Movies" / "Iron Man (2008)" / "movie.nfo"
    nfo_path.unlink()
    pipe.sync(trigger="nfo")
    assert nfo_path.is_file()


def test_a_stale_nfo_is_rewritten_byte_for_byte(pipeline, library: Fixture) -> None:
    pipe, _ = pipeline
    pipe.sync(trigger="first")
    nfo_path = library.clone / "Movies" / "Iron Man (2008)" / "movie.nfo"
    nfo_path.write_text("<movie><title>wrong</title></movie>", encoding="utf-8")
    pipe.sync(trigger="nfo")
    assert "<sorttitle>MCU 01.01</sorttitle>" in nfo_path.read_text(encoding="utf-8")


def test_prune_disabled_leaves_the_clone_alone(tmp_path: Path) -> None:
    library = build_library(tmp_path, MF_PRUNE_ENABLED="false")
    store = SqliteStateStore(library.state / "db.sqlite")
    try:
        pipe = Pipeline(library.settings, store, Linker(), dry_run=False, plugins=library.plugins)
        pipe.sync(trigger="first")
        source = library.source("anime") / ANIME_INAZUMA / "Inazuma Eleven (ITA) (2008) - 003.mp4"
        target = (
            library.clone
            / "Anime"
            / "Inazuma Eleven (2008)"
            / "Season 01"
            / "Inazuma Eleven (2008) - S01E03.mp4"
        )
        source.unlink()
        report = pipe.sync(trigger="prune")
        # A kept entry is still a link, so it dangles once the source is gone:
        # the check is that the entry itself survived, not that it resolves.
        assert fsutil.exists(target)
        outcome = _outcome(report, "anime")
        skips = [op for op in outcome.plan.ops if op.kind == "SKIP"]
        assert any(op.detail_dict().get("reason") == "prune disabled" for op in skips)
    finally:
        store.close()


def test_dry_run_writes_nothing_and_creates_no_run(library: Fixture) -> None:
    store = SqliteStateStore(library.state / "db.sqlite")
    try:
        pipe = Pipeline(library.settings, store, Linker(), dry_run=True, plugins=library.plugins)
        report = pipe.sync(trigger="dry")
        assert report.ok
        assert not library.clone.exists() or not any(library.clone.rglob("*.mkv"))
        assert store.recent_runs(5) == []
        assert store.pending_count() == 0
    finally:
        store.close()


def test_collision_prefers_the_higher_resolution(pipeline, library: Fixture) -> None:
    pipe, _ = pipeline
    folder = library.source("shows") / SHOWS_DIAVOLI
    write(folder / "Diavoli (2020) 720p - S01E01.mkv")
    report = pipe.sync(trigger="collision")
    outcome = _outcome(report, "shows")
    targets = [op.target_path for op in outcome.plan.ops if op.kind == "LINK_CREATE"]
    episode = [t for t in targets if t.endswith("S01E01.mkv")]
    assert len(episode) == 1
    assert any("collision" in warning for warning in outcome.plan.warnings)
    assert any(
        op.kind == "SKIP" and op.detail_dict().get("reason") == "collision"
        for op in outcome.plan.ops
    )


def test_interrupted_run_leaves_a_recoverable_pending_row(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    target = library.clone / "Movies" / "Iron Man (2008)" / "Iron Man (2008).mkv"
    source = library.source("shows") / SHOWS_MCU
    target.unlink()
    stats = source.stat()
    store.put_pending(
        LinkRecord(
            source_path=fsutil.normalise(source),
            source_dev=stats.st_dev,
            source_ino=stats.st_ino,
            source_size=stats.st_size,
            source_mtime_ns=stats.st_mtime_ns,
            target_path=fsutil.normalise(target),
            target_dev=stats.st_dev,
            target_ino=0,
            target_size=0,
            library="movies",
            plugin_id="streaming_community",
            root_id="shows",
            nfo_path=None,
            nfo_sha256=None,
            sort_title=None,
            franchise=None,
            display_order=None,
            created_ts=0,
            verified_ts=None,
            status="pending",
        )
    )
    report = pipe.sync(trigger="recover")
    assert report.ok
    assert target.exists()
    assert store.pending_count() == 0


def test_hardlink_mode_refuses_a_title_on_another_volume(library: Fixture) -> None:
    """A hard link cannot cross volumes, so the plan says so instead of failing later."""
    settings = replace(library.settings, link_mode="hardlink")
    source = MediaFile(
        path=Path("E:/Shows/Linked (2020)/Linked (2020).mkv"),
        relpath=PurePath("Linked (2020)/Linked (2020).mkv"),
        size=1,
        mtime_ns=1,
        dev=-1,
        ino=1,
        root_id="shows",
    )
    item = PlannedItem(
        source=source,
        target=TargetPath("movies", PurePath("Linked (2020)/Linked (2020).mkv")),
        nfos=(),
        sort_title=None,
        franchise=None,
        order=None,
        plugin_id="streaming_community",
    )
    scan = ScanResult(
        root_id="shows",
        root_path=library.shows,
        files=(source,),
        dirs=(),
        signature="",
        skipped=(),
    )

    report = Planner(settings).build(
        root_id="shows", scan=scan, items=(item,), previous={}
    )

    assert report.errors
    assert any("cross volumes" in error for error in report.errors)
    assert not [op for op in report.ops if op.kind.startswith("LINK")]


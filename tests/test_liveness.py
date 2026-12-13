"""A deleted source frees its bytes at once; the clone entry follows within a tick."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from mediaforge import fsutil
from mediaforge import liveness as liveness_module
from mediaforge.linker import Linker
from mediaforge.liveness import LivenessSweeper
from mediaforge.reconciler import prune_empty_library_dirs
from mediaforge.state import SqliteStateStore

from .conftest import Fixture, link_dir, requires_symlinks, write

pytestmark = requires_symlinks

SHOWS_MCU = Path("MCU 1.1 - Iron Man (2008)") / "MCU 1.1 - Iron Man (2008) 1080p.mkv"
ANIME_INAZUMA = Path("Inazuma Eleven (ITA) (2008)")


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _sweeper(library: Fixture, store: SqliteStateStore, clock: Clock) -> LivenessSweeper:
    """One fake clock for both, so a test advances the schedule and the grace window."""
    return LivenessSweeper(
        library.settings,
        store,
        Linker(),
        clock=clock,
        wall=clock,
        sleeper=clock.advance,
    )


def test_a_deleted_source_prunes_the_entry_after_the_grace_window(
    pipeline, library: Fixture
) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    source = library.source("shows") / SHOWS_MCU
    target = library.clone / "Movies" / "Iron Man (2008)" / "Iron Man (2008).mkv"
    assert os.path.islink(target)

    source.unlink()
    clock = Clock()
    sweeper = _sweeper(library, store, clock)

    assert sweeper.sweep().pruned == []
    clock.advance(library.settings.liveness_grace_s + 0.5)
    result = sweeper.sweep()

    assert result.pruned == [fsutil.normalise(target)]
    assert not fsutil.exists(target)
    assert store.get_link(fsutil.normalise(source)) is None


def test_a_deleted_series_removes_its_folder_and_show_nfo(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    source_dir = library.source("anime") / ANIME_INAZUMA
    show_dir = library.clone / "Anime" / "Inazuma Eleven (2008)"
    assert (show_dir / "tvshow.nfo").is_file()

    for path in source_dir.iterdir():
        path.unlink()
    source_dir.rmdir()

    clock = Clock()
    sweeper = _sweeper(library, store, clock)
    sweeper.sweep()
    clock.advance(library.settings.liveness_grace_s + 0.5)
    result = sweeper.sweep()

    assert len(result.pruned) == 2
    assert not show_dir.exists()
    assert [row for row in store.iter_links() if "Inazuma" in row.target_path] == []


def test_a_title_folder_that_still_holds_something_keeps_its_show_nfo(
    pipeline, library: Fixture
) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    source_dir = library.source("anime") / ANIME_INAZUMA
    show_dir = library.clone / "Anime" / "Inazuma Eleven (2008)"
    stray = show_dir / "notes.txt"
    stray.write_text("not this tool's file", encoding="utf-8")

    for path in source_dir.iterdir():
        path.unlink()
    source_dir.rmdir()

    clock = Clock()
    sweeper = _sweeper(library, store, clock)
    sweeper.sweep()
    clock.advance(library.settings.liveness_grace_s + 0.5)
    result = sweeper.sweep()

    assert result.pruned
    assert stray.is_file()
    assert (show_dir / "tvshow.nfo").is_file()


def test_a_foreign_file_at_the_target_is_never_pruned(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    source = library.source("shows") / SHOWS_MCU
    target = library.clone / "Movies" / "Iron Man (2008)" / "Iron Man (2008).mkv"

    target.unlink()
    target.write_bytes(b"a real file someone put here")
    source.unlink()

    clock = Clock()
    sweeper = _sweeper(library, store, clock)
    sweeper.sweep()
    clock.advance(library.settings.liveness_grace_s + 0.5)
    result = sweeper.sweep()

    assert result.pruned == []
    assert result.errors
    assert target.read_bytes() == b"a real file someone put here"


def test_a_dry_run_reports_without_touching_anything(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    source = library.source("shows") / SHOWS_MCU
    target = library.clone / "Movies" / "Iron Man (2008)" / "Iron Man (2008).mkv"
    source.unlink()

    clock = Clock()
    sweeper = LivenessSweeper(library.settings, store, Linker(), dry_run=True, clock=clock)
    sweeper.sweep()
    clock.advance(library.settings.liveness_grace_s + 0.5)
    result = sweeper.sweep()

    assert result.pruned == [fsutil.normalise(target)]
    assert fsutil.exists(target)
    assert store.get_link(fsutil.normalise(source)) is not None


def test_an_unreadable_source_root_pauses_pruning_instead_of_emptying_the_clone(
    pipeline, library: Fixture, tmp_path: Path
) -> None:
    """An unplugged drive reads as 'every file deleted'; it must not be acted on."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    source = library.source("shows") / SHOWS_MCU
    target = library.clone / "Movies" / "Iron Man (2008)" / "Iron Man (2008).mkv"
    source.unlink()

    away = tmp_path / "source-shows-away"
    library.source("shows").rename(away)
    clock = Clock()
    sweeper = _sweeper(library, store, clock)
    try:
        assert sweeper.sweep().paused_roots == {"shows"}
        clock.advance(library.settings.liveness_grace_s + 0.5)
        result = sweeper.sweep()
        assert result.pruned == []
        assert result.paused_roots == {"shows"}
        assert store.get_link(fsutil.normalise(source)) is not None
        assert fsutil.exists(target)
    finally:
        away.rename(library.source("shows"))

    clock.advance(library.settings.liveness_grace_s + 0.5)
    sweeper.sweep()
    clock.advance(library.settings.liveness_grace_s + 0.5)
    assert sweeper.sweep().pruned == [fsutil.normalise(target)]
    assert not fsutil.exists(target)


def test_a_dangling_link_with_no_row_is_still_swept(pipeline, library: Fixture) -> None:
    """The database can forget a link (restore, killed run); the tree must not.

    No grace window: nothing is being replaced behind a row here, and the clock
    that would hold one dies with this ``sweep`` child.
    """
    pipe, store = pipeline
    pipe.sync(trigger="first")
    source = library.source("shows") / SHOWS_MCU
    target = library.clone / "Movies" / "Iron Man (2008)" / "Iron Man (2008).mkv"
    assert os.path.islink(target)

    source.unlink()
    store.delete_link(fsutil.normalise(source))
    assert store.get_link(fsutil.normalise(source)) is None

    result = _sweeper(library, store, Clock()).sweep()

    assert fsutil.normalise(target) in result.pruned
    assert not fsutil.exists(target)
    assert "movies" in [name for name, _ in store.dirty_entries()]


def test_a_rowless_link_into_a_title_on_another_volume_is_still_pruned(
    pipeline, library: Fixture, tmp_path: Path
) -> None:
    """The title probe still names the volume, but only for a link that needs it."""
    pipe, store = pipeline
    external = tmp_path / "external-volume"
    write(external / "Linked (2020) 1080p.mkv")
    if not link_dir(library.source("shows") / "Linked (2020)", external):
        pytest.skip("this host cannot create a directory link")

    pipe.sync(trigger="first", root_ids=("shows",))
    source = external / "Linked (2020) 1080p.mkv"
    target = library.clone / "Movies" / "Linked (2020)" / "Linked (2020).mkv"
    assert os.path.islink(target)

    source.unlink()
    store.delete_link(fsutil.normalise(source))
    result = _sweeper(library, store, Clock()).sweep()

    assert fsutil.normalise(target) in result.pruned
    assert not fsutil.exists(target)


def test_a_clean_tree_pass_does_not_probe_the_source_titles(
    pipeline, library: Fixture, monkeypatch
) -> None:
    """Probing every title is ~34 000 file operations: not paid when nothing dangles."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    calls: list[str] = []
    real = liveness_module.probe_title_dirs

    def counted(source, exclude_globs):
        calls.append(str(source))
        return real(source, exclude_globs)

    monkeypatch.setattr(liveness_module, "probe_title_dirs", counted)

    result = _sweeper(library, store, Clock()).sweep()

    assert result.tree_walked is True
    assert result.pruned == []
    assert calls == [], "a tree with nothing dangling must not read the source side"


def test_the_tree_pass_leaves_a_healthy_link_alone(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    target = library.clone / "Movies" / "Iron Man (2008)" / "Iron Man (2008).mkv"

    clock = Clock()
    sweeper = _sweeper(library, store, clock)
    for _ in range(3):
        assert sweeper.sweep().pruned == []
        clock.advance(library.settings.orphan_scan_interval_s + 1.0)

    assert os.path.islink(target)
    assert os.path.exists(str(target))


def test_a_dangling_link_pointing_outside_the_roots_is_not_touched(
    pipeline, library: Fixture, tmp_path: Path
) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    stray = library.clone / "Movies" / "Stray (1999)" / "Stray (1999).mkv"
    stray.parent.mkdir(parents=True)
    os.symlink(str(tmp_path / "somewhere-else.mkv"), str(stray))

    clock = Clock()
    sweeper = _sweeper(library, store, clock)
    sweeper.sweep()
    clock.advance(library.settings.orphan_scan_interval_s + 1.0)
    sweeper.sweep()
    clock.advance(library.settings.orphan_scan_interval_s + 1.0)
    result = sweeper.sweep()

    assert result.pruned == []
    assert fsutil.exists(stray)


def test_the_tree_pass_clears_a_folder_nfo_left_by_an_interrupted_run(
    pipeline, library: Fixture
) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    hollow = library.clone / "Movies" / "Left Behind (1999)"
    hollow.mkdir(parents=True)
    (hollow / "movie.nfo").write_text("<movie/>", encoding="utf-8")

    clock = Clock()
    sweeper = _sweeper(library, store, clock)
    sweeper.sweep()
    clock.advance(library.settings.orphan_scan_interval_s + 1.0)
    sweeper.sweep()

    assert not (hollow / "movie.nfo").exists()
    assert not hollow.exists()


def test_the_tree_pass_can_be_turned_off(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    source = library.source("shows") / SHOWS_MCU
    target = library.clone / "Movies" / "Iron Man (2008)" / "Iron Man (2008).mkv"
    source.unlink()
    store.delete_link(fsutil.normalise(source))

    clock = Clock()
    settings = replace(library.settings, orphan_scan_interval_s=0.0)
    sweeper = LivenessSweeper(settings, store, Linker(), clock=clock, wall=clock)
    for _ in range(3):
        sweeper.sweep()
        clock.advance(600.0)

    assert fsutil.exists(target)


def test_a_second_sweep_child_does_not_walk_the_tree_again(
    pipeline, library: Fixture
) -> None:
    """The schedule lives in the database, so a fresh child inherits it."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    clock = Clock()

    first = _sweeper(library, store, clock).sweep()
    clock.advance(library.settings.orphan_scan_interval_s - 1.0)
    second = _sweeper(library, store, clock).sweep()

    assert first.tree_walked is True
    assert second.tree_walked is False
    assert second.tree_links == 0


def test_a_run_that_never_finished_wakes_the_tree_pass_early(
    pipeline, library: Fixture
) -> None:
    """A link written by a run that died before recording it has no row at all."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    clock = Clock()
    _sweeper(library, store, clock).sweep()

    clock.advance(60.0)
    assert _sweeper(library, store, clock).sweep().tree_walked is False

    store.begin_run("sync", int(clock.now))
    clock.advance(60.0)
    walked = _sweeper(library, store, clock).sweep()
    clock.advance(60.0)
    after = _sweeper(library, store, clock).sweep()

    assert walked.tree_walked is True, "a killed run leaves entries no row explains"
    assert after.tree_walked is False, "one old crash must not wake every later sweep"


def test_the_tree_pass_reports_the_file_operations_it_issued(
    pipeline, library: Fixture
) -> None:
    """A pass that must run says what it cost: operations, per library, not bytes."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    clock = Clock()
    readings = iter(range(0, 100_000, 100))
    sweeper = LivenessSweeper(
        library.settings,
        store,
        Linker(),
        clock=clock,
        wall=clock,
        sleeper=clock.advance,
        op_counter=lambda: next(readings),
    )

    result = sweeper.sweep(grace_s=0.0)

    assert result.tree_walked is True
    assert result.tree_ops_by_library, "one number per library the walk entered"
    assert set(result.tree_ops_by_library.values()) == {100}
    assert result.tree_ops == 100 * len(result.tree_ops_by_library)
    assert result.tree_seconds >= 0
    assert result.row_ops == 100, "the liveness pass is measured the same way"


def test_a_platform_without_an_operation_counter_reports_no_number(
    pipeline, library: Fixture
) -> None:
    """Unknown is not zero: a walk that cannot be measured claims no figure."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    clock = Clock()
    sweeper = LivenessSweeper(
        library.settings,
        store,
        Linker(),
        clock=clock,
        wall=clock,
        sleeper=clock.advance,
        op_counter=lambda: None,
    )

    result = sweeper.sweep(grace_s=0.0)

    assert result.tree_walked is True
    assert result.tree_ops is None
    assert result.tree_ops_by_library == {}
    assert result.row_ops is None, "unknown is not zero for the liveness pass either"


def test_the_tree_pass_stops_at_its_time_budget_and_resumes(pipeline, library: Fixture) -> None:
    """A wall-clock cap, not a link count: the disk owns the slow variable."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    total = _count_links(library.clone)
    settings = replace(
        library.settings,
        orphan_scan_budget_entries=0,
        orphan_scan_max_seconds=2.0,
        orphan_scan_links_per_second=4.0,
    )
    clock = Clock()
    sweeper = LivenessSweeper(
        settings, store, Linker(), clock=clock, wall=clock, sleeper=clock.advance
    )

    first = sweeper.sweep(grace_s=0.0)

    assert total > 8, "the fixture must outlast the time budget for this to prove anything"
    assert first.tree_continues is True
    assert first.tree_links == 8, "2 s at a declared 4 links/s is 8 links, then stop"
    assert store.get_meta("orphan_scan_cursor") == "8"

    second = sweeper.sweep(grace_s=0.0)

    assert second.tree_walked is True, "the next tick continues instead of restarting"
    assert second.tree_links == total - 8


def test_the_tree_pass_paces_itself_to_the_declared_rate(pipeline, library: Fixture) -> None:
    """The pass declares an op rate; the wall time follows from the link count."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    total = _count_links(library.clone)
    settings = replace(
        library.settings,
        orphan_scan_max_seconds=0.0,
        orphan_scan_links_per_second=10.0,
        liveness_entries_per_second=0.0,
    )
    clock = Clock()
    sweeper = LivenessSweeper(
        settings, store, Linker(), clock=clock, wall=clock, sleeper=clock.advance
    )
    started = clock.now

    result = sweeper.sweep(grace_s=0.0)

    assert result.tree_links == total
    assert result.tree_continues is False
    assert clock.now - started == pytest.approx(total / 10.0)


def test_one_walk_covers_the_tree_over_several_budgeted_ticks(
    pipeline, library: Fixture
) -> None:
    """A budget bounds one tick; the count cursor makes the next one continue."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    total = _count_links(library.clone)
    settings = replace(library.settings, orphan_scan_budget_entries=1)
    clock = Clock()
    sweeper = LivenessSweeper(
        settings, store, Linker(), clock=clock, wall=clock, sleeper=clock.advance
    )

    walked = ticks = 0
    while True:
        result = sweeper.sweep(grace_s=0.0)
        walked += result.tree_links
        ticks += 1
        if not result.tree_continues:
            break
        assert ticks < total + 2

    assert total > 1, "the fixture must hold more than one link for this to mean anything"
    assert walked == total
    assert ticks == total

    source = library.source("shows") / SHOWS_MCU
    target = library.clone / "Movies" / "Iron Man (2008)" / "Iron Man (2008).mkv"
    source.unlink()
    store.delete_link(fsutil.normalise(source))
    for _ in range(total + 1):
        result = sweeper.sweep(grace_s=0.0, force_tree=True)
        if result.pruned:
            break

    assert result.pruned == [fsutil.normalise(target)]
    assert fsutil.exists(target) is False


def _count_links(root: Path) -> int:
    total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            name
            for name in dirnames
            if not fsutil.is_reparse_point(Path(dirpath) / name)
        ]
        total += sum(1 for name in filenames if fsutil.is_symlink(Path(dirpath) / name))
    return total


def test_a_row_naming_a_path_outside_the_clone_root_is_refused(
    pipeline, library: Fixture, tmp_path: Path
) -> None:
    """Provenance is "this tool made the entry", and it never wrote this one.

    A restored database, a clone root that moved or a hand-edited row can name
    anything at all; the recorded inode would even make the ownership test pass
    for a real file elsewhere. Nothing outside the tree this tool writes may be
    unlinked, however convincing the row looks.
    """
    pipe, store = pipeline
    pipe.sync(trigger="first")
    source = library.source("shows") / SHOWS_MCU
    row = store.get_link(fsutil.normalise(source))
    assert row is not None
    clone_target = Path(row.target_path)

    outside = tmp_path / "elsewhere" / "not-ours.mkv"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"a file this tool never wrote")
    store.put_pending(
        replace(
            row,
            target_path=str(outside),
            target_ino=fsutil.inode_of(outside)[1],
            nfo_path=None,
            status="done",
        )
    )
    clone_target.unlink()
    source.unlink()

    result = _sweeper(library, store, Clock()).sweep(grace_s=0.0)

    assert outside.is_file(), "liveness must not delete anything outside the clone root"
    assert result.pruned == []
    assert any("outside the clone root" in error for error in result.errors)


def test_a_title_whose_volume_is_away_keeps_its_rows_and_its_links(
    pipeline, library: Fixture, tmp_path: Path
) -> None:
    """A linked title that cannot be read is not a deleted title."""
    pipe, store = pipeline
    external = tmp_path / "external"
    write(external / "Linked (2020) 1080p.mkv")
    if not link_dir(library.source("shows") / "Linked (2020)", external):
        pytest.skip("this host cannot create a directory link")

    pipe.sync(trigger="first", root_ids=("shows",))
    source = external / "Linked (2020) 1080p.mkv"
    target = library.clone / "Movies" / "Linked (2020)" / "Linked (2020).mkv"
    assert os.path.islink(target)
    linked = fsutil.link_target(target)
    assert linked is not None and fsutil.normalise(linked) == fsutil.normalise(source)
    row = store.get_link(fsutil.normalise(source))
    assert row is not None

    away = tmp_path / "external-away"
    external.rename(away)

    report = pipe.sync(trigger="second", root_ids=("shows",))

    assert report.ok
    plan = report.roots[0].plan
    assert plan is not None
    assert any("keeping every tracked entry" in warning for warning in plan.warnings)
    assert not [op for op in plan.ops if op.kind == "FILE_PRUNE"]
    assert fsutil.exists(target)
    assert store.get_link(fsutil.normalise(source)) is not None

    clock = Clock()
    sweeper = _sweeper(library, store, clock)
    sweeper.sweep(grace_s=0.0)
    clock.advance(library.settings.liveness_grace_s + 0.5)
    swept = sweeper.sweep(grace_s=0.0)

    assert swept.pruned == []
    assert any("Linked (2020)" in entry for entry in swept.kept)
    assert fsutil.exists(target)
    assert store.get_link(fsutil.normalise(source)) is not None

    away.rename(external)
    pipe.sync(trigger="third", root_ids=("shows",))
    assert target.is_file()


def test_a_directory_link_inside_the_clone_tree_is_never_removed(
    pipeline, library: Fixture, tmp_path: Path
) -> None:
    """``rmtree``/``rmdir`` on a junction reaches or leaves the wrong thing."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    external = tmp_path / "external"
    write(external / "keep.mkv")
    link = library.clone / "Movies" / "Linked (2020)"
    link.parent.mkdir(parents=True, exist_ok=True)
    if not link_dir(link, external):
        pytest.skip("this host cannot create a directory link")

    assert fsutil.remove_empty_dir(link) is False
    assert os.path.lexists(link)

    removed = prune_empty_library_dirs(library.settings, {"movies"})

    assert link not in removed
    assert os.path.lexists(link)
    assert (external / "keep.mkv").is_file()


def test_the_tree_walk_does_not_descend_a_directory_link(
    pipeline, library: Fixture, tmp_path: Path
) -> None:
    """``os.walk`` descends a junction; the entries beyond it are not this tool's."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    external = tmp_path / "external"
    write(external / "keep.mkv")
    gone = library.source("shows") / "Gone (1999)" / "Gone (1999) 1080p.mkv"
    os.symlink(str(gone), str(external / "foreign.mkv"), target_is_directory=False)
    link = library.clone / "Movies" / "Linked (2020)"
    if not link_dir(link, external):
        pytest.skip("this host cannot create a directory link")

    result = _sweeper(library, store, Clock()).sweep()

    assert result.pruned == []
    assert os.path.lexists(external / "foreign.mkv"), "a delete outside the tree it writes"
    assert (external / "keep.mkv").is_file()


def test_a_folder_holding_only_this_tools_own_files_is_removed(library: Fixture) -> None:
    """The ghost a fold leaves: art and NFOs, no episodes, so Jellyfin keeps a tile.

    ``rmdir`` refuses the folder because it is not empty, and the sweep used to
    stop there - a series with zero episodes stayed in the library for good.
    """
    title = library.clone / "Anime" / "Haikyu!! 4 Part 2 (2020)"
    season = title / "Season 01"
    write(title / "tvshow.nfo", b"<tvshow/>")
    write(title / "poster.jpg", b"jpeg")
    write(season / "season.nfo", b"<season/>")
    write(season / "poster.jpg", b"jpeg")

    removed = prune_empty_library_dirs(library.settings, {"anime"})

    assert title in removed
    assert not title.exists()
    assert removed == [season, title]


def test_one_foreign_file_keeps_the_folder(library: Fixture) -> None:
    title = library.clone / "Anime" / "Haikyu!! 4 Part 2 (2020)"
    write(title / "tvshow.nfo", b"<tvshow/>")
    write(title / "poster.jpg", b"jpeg")
    write(title / "Haikyu!! 4 Part 2 (2020) - S01E01.srt", b"1\n00:00:01,000 --> 00:00:02,000\n")

    removed = prune_empty_library_dirs(library.settings, {"anime"})

    assert removed == []
    assert (title / "poster.jpg").is_file()
    assert (title / "tvshow.nfo").is_file()


def _source_folders(store: SqliteStateStore) -> list[str]:
    return sorted({os.path.dirname(row.source_path) for row in store.iter_links()})


def test_the_liveness_pass_reads_a_folder_once_instead_of_a_stat_per_row(
    pipeline, library: Fixture, monkeypatch
) -> None:
    """The unit is the directory read: a present row costs no file operation.

    One ``lexists`` per row is a seek per row - 5 915 of them every 30 s on this
    host's library, which cold is the ~74 s the row pass used to need. A folder's
    own read answers every row that lives in it, so the pass opens the folder and
    asks the file only about a name the folder did not list.
    """
    pipe, store = pipeline
    pipe.sync(trigger="first")
    folders = _source_folders(store)
    asked: list[str] = []
    real_exists = fsutil.exists

    def counted(path):
        asked.append(str(path))
        return real_exists(path)

    monkeypatch.setattr(liveness_module.fsutil, "exists", counted)

    result = _sweeper(library, store, Clock()).sweep(grace_s=0.0)

    assert result.row_entries == len(list(store.iter_links()))
    assert result.row_folders == len(folders)
    assert result.row_continues is False
    assert asked == [], "every present row was answered by its folder's own read"


def test_the_liveness_pass_stops_at_its_entry_budget_and_resumes(
    pipeline, library: Fixture
) -> None:
    """A declared budget, and a cursor: the next tick continues, it does not restart."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    rows = sorted(store.iter_links(), key=lambda row: row.source_path)
    folders = _source_folders(store)
    settings = replace(
        library.settings,
        liveness_budget_entries=2,
        liveness_max_seconds=0.0,
        liveness_entries_per_second=0.0,
        orphan_scan_interval_s=0.0,
    )
    clock = Clock()
    sweeper = LivenessSweeper(
        settings, store, Linker(), clock=clock, wall=clock, sleeper=clock.advance
    )

    first = sweeper.sweep(grace_s=0.0)

    assert first.row_entries == 2
    assert first.row_continues is True
    assert store.get_meta("row_scan_cursor") == rows[1].source_path

    judged = first.row_entries
    for _ in range(len(folders) + 1):
        result = sweeper.sweep(grace_s=0.0)
        judged += result.row_entries
        if not result.row_continues:
            break

    assert result.row_continues is False
    assert judged == len(rows), "a cycle judges every row once, across its ticks"
    assert store.get_meta("row_scan_cursor") == ""


def test_a_hand_run_ignores_the_declared_budget(pipeline, library: Fixture) -> None:
    """A person typing ``sweep`` asked for the repair; a timer asks for a share."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    rows = list(store.iter_links())
    settings = replace(
        library.settings,
        liveness_budget_entries=1,
        liveness_max_seconds=0.0,
        liveness_entries_per_second=0.0,
        orphan_scan_interval_s=0.0,
    )
    clock = Clock()
    sweeper = LivenessSweeper(
        settings, store, Linker(), clock=clock, wall=clock, sleeper=clock.advance
    )

    result = sweeper.sweep(grace_s=0.0, force_rows=True)

    assert result.row_entries == len(rows)
    assert result.row_continues is False
    assert store.get_meta("row_scan_cursor") == ""


def test_the_liveness_pass_stops_at_its_time_budget_and_resumes(
    pipeline, library: Fixture
) -> None:
    """A wall-clock cap, not a count: the disk owns the slow variable."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    rows = sorted(store.iter_links(), key=lambda row: row.source_path)
    settings = replace(
        library.settings,
        liveness_budget_entries=0,
        liveness_max_seconds=1.0,
        liveness_entries_per_second=2.0,
        orphan_scan_interval_s=0.0,
    )
    clock = Clock()
    sweeper = LivenessSweeper(
        settings, store, Linker(), clock=clock, wall=clock, sleeper=clock.advance
    )

    first = sweeper.sweep(grace_s=0.0)

    assert first.row_continues is True
    assert first.row_entries == 2, "1 s at a declared 2 entries/s is 2 entries, then stop"
    assert store.get_meta("row_scan_cursor") == rows[1].source_path

    second = sweeper.sweep(grace_s=0.0)

    assert second.row_entries >= 1, "the next tick continues past the row it reached"


def test_the_liveness_pass_paces_itself_to_the_declared_rate(pipeline, library: Fixture) -> None:
    """The pass declares a judge rate; its wall time follows from the rows."""
    pipe, store = pipeline
    pipe.sync(trigger="first")
    rows = list(store.iter_links())
    folders = _source_folders(store)
    settings = replace(
        library.settings,
        liveness_budget_entries=0,
        liveness_max_seconds=0.0,
        liveness_entries_per_second=4.0,
        orphan_scan_interval_s=0.0,
    )
    clock = Clock()
    sweeper = LivenessSweeper(
        settings, store, Linker(), clock=clock, wall=clock, sleeper=clock.advance
    )
    started = clock.now

    result = sweeper.sweep(grace_s=0.0)

    assert result.row_entries == len(rows)
    assert result.row_folders == len(folders)
    assert result.row_continues is False
    assert clock.now - started == pytest.approx(len(rows) / 4.0)


def test_an_unreadable_folder_is_asked_row_by_row_and_prunes_nothing(
    pipeline, library: Fixture, monkeypatch
) -> None:
    """An unreadable folder is not an empty one, so the rows are still asked.

    The folder read is an optimisation, never the authority: when it fails the
    pass falls back to one ``lexists`` per row and reaches the same answer the
    per-row pass always did.
    """
    pipe, store = pipeline
    pipe.sync(trigger="first")
    victim = sorted(store.iter_links(), key=lambda row: row.source_path)[0]
    folder = os.path.dirname(victim.source_path)
    real_scandir = os.scandir
    asked: list[str] = []

    def refusing(path):
        if os.path.normcase(str(path)) == os.path.normcase(folder):
            raise PermissionError(13, "denied", str(path))
        return real_scandir(path)

    real_exists = fsutil.exists

    def counted(path):
        asked.append(os.path.normcase(str(path)))
        return real_exists(path)

    monkeypatch.setattr(liveness_module.os, "scandir", refusing)
    monkeypatch.setattr(liveness_module.fsutil, "exists", counted)

    result = _sweeper(library, store, Clock()).sweep(grace_s=0.0)

    assert result.row_entries == len(list(store.iter_links()))
    assert result.pruned == []
    assert os.path.normcase(victim.source_path) in asked
    assert len(asked) <= 1, "only the title whose folder could not be read is asked"


def test_a_row_missing_in_an_earlier_chunk_is_pruned_after_the_grace_window(
    pipeline, library: Fixture
) -> None:
    """A chunk boundary must not swallow the row a one-shot ``sweep`` flagged.

    ``sweep`` waits the window once and runs a second pass; with a budget the
    second pass starts past the row it already flagged, so the rows still waiting
    out the window have to be re-asked first or the command could never prune.
    """
    pipe, store = pipeline
    pipe.sync(trigger="first")
    victim = sorted(store.iter_links(), key=lambda row: row.source_path)[0]
    Path(victim.source_path).unlink()
    settings = replace(
        library.settings,
        liveness_budget_entries=1,
        liveness_max_seconds=0.0,
        liveness_entries_per_second=0.0,
        orphan_scan_interval_s=0.0,
    )
    clock = Clock()
    sweeper = LivenessSweeper(
        settings, store, Linker(), clock=clock, wall=clock, sleeper=clock.advance
    )
    grace = library.settings.liveness_grace_s

    first = sweeper.sweep(grace_s=grace)

    assert first.pruned == [], "inside the grace window the entry stays"
    assert sweeper.pending == 1
    assert store.get_meta("row_scan_cursor") == victim.source_path

    clock.advance(grace + 0.5)
    second = sweeper.sweep(grace_s=grace)

    assert second.pruned == [fsutil.normalise(victim.target_path)]
    assert not fsutil.exists(victim.target_path)

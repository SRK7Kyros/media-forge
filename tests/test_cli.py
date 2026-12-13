"""The verbs, driven through ``main`` exactly as a user types them.

The unit tests cover the pieces; this file covers the seam the scheduled task
uses: ``sync`` writes, ``sweep`` removes, ``sync --full`` does both, and a config
that cannot work exits 2 instead of half-running.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from mediaforge.cli import _cmd_daemon, _sweep_lines, build_parser, main
from mediaforge.exitcodes import EXIT_CONFIG, EXIT_LOCKED, EXIT_OK
from mediaforge.liveness import SweepResult
from mediaforge.state import SingleInstanceLock, SqliteStateStore

from .conftest import Fixture, build_library, make_env, requires_symlinks, write


def _use(monkeypatch: pytest.MonkeyPatch, library: Fixture) -> str:
    """Point the CLI at the fixture's library the way ``.env`` would."""
    env = make_env(
        library.clone,
        library.state,
        {"shows": library.shows, "anime": library.anime},
        MF_JELLYFIN_REFRESH="false",
        MF_SETTLE_SECONDS="0",
        MF_LIVENESS_GRACE_SECONDS="0",
    )
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return str(library.settings.repo_root)


def _link_for(library: Fixture, needle: str):
    store = SqliteStateStore(library.state / "mediaforge.db")
    try:
        rows = list(store.iter_links())
    finally:
        store.close()
    return next(row for row in rows if needle in row.source_path)


@requires_symlinks
def test_sync_writes_and_sweep_removes_the_entry(tmp_path: Path, monkeypatch, capsys) -> None:
    library = build_library(tmp_path)
    root = _use(monkeypatch, library)
    assert main(["sync", "--root", root, "--apply"]) == EXIT_OK

    row = _link_for(library, "S01E01")
    assert os.path.lexists(row.target_path), "sync must have created the link"
    capsys.readouterr()

    Path(row.source_path).unlink()
    assert main(["sweep", "--root", root, "--apply", "--grace", "0"]) == EXIT_OK

    assert not os.path.lexists(row.target_path)
    assert "pruned" in capsys.readouterr().out


@requires_symlinks
def test_sweep_dry_run_reports_but_keeps_the_entry(tmp_path: Path, monkeypatch, capsys) -> None:
    library = build_library(tmp_path)
    root = _use(monkeypatch, library)
    assert main(["sync", "--root", root, "--apply"]) == EXIT_OK
    row = _link_for(library, "S01E01")
    Path(row.source_path).unlink()
    capsys.readouterr()

    assert main(["sweep", "--root", root, "--dry-run", "--grace", "0"]) == EXIT_OK

    assert os.path.lexists(row.target_path)
    out = capsys.readouterr().out
    assert "dry run" in out
    assert "pruned" in out


def test_sweep_on_a_clean_tree_says_so(tmp_path: Path, monkeypatch, capsys) -> None:
    library = build_library(tmp_path)
    root = _use(monkeypatch, library)
    assert main(["sweep", "--root", root, "--apply", "--grace", "0"]) == EXIT_OK
    assert "no dangling entries" in capsys.readouterr().out


def test_sync_full_reports_the_sweep_in_its_payload(tmp_path: Path, monkeypatch, capsys) -> None:
    """``--full`` is the safety net the daemon runs periodically, so it is observable."""
    library = build_library(tmp_path)
    root = _use(monkeypatch, library)
    assert main(["sync", "--root", root, "--dry-run", "--full", "--json"]) == EXIT_OK

    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    sweep = payload["sweep"]
    assert sweep["dry_run"] is True
    assert sweep["pruned"] == []
    assert sweep["errors"] == []
    assert sweep["kept_titles"] == []
    assert sweep["libraries"] == []
    assert sweep["paused_roots"] == []
    # A dry run writes nothing, so nothing has recorded a schedule and the
    # first pass is due. An empty clone has no links to examine.
    tree = sweep["tree"]
    assert tree["walked"] is True
    assert tree["links"] == 0
    assert tree["continues"] is False
    assert set(tree) == {
        "walked",
        "links",
        "continues",
        "seconds",
        "ops",
        "ops_by_library",
        "ops_per_second",
    }
    assert tree["ops"] is None or tree["ops"] >= 0
    rows = sweep["rows"]
    assert rows["entries"] == 0, "an empty clone has no rows to judge"
    assert rows["continues"] is False
    assert set(rows) == {"folders", "entries", "continues", "seconds", "ops", "ops_per_second"}
    assert rows["ops"] is None or rows["ops"] >= 0


def test_a_sweep_skips_rather_than_queues_while_a_writer_holds_the_lock(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """A second pass is never queued behind a running one: it says so and exits.

    The tree pass is the expensive part of a sweep, and two of them over one clone
    is exactly what the schedule exists to prevent - so the guard is the state
    lock, not a queue that would run the walk later anyway.
    """
    library = build_library(tmp_path)
    root = _use(monkeypatch, library)
    holder = SingleInstanceLock(library.state / "mediaforge.lock")
    assert holder.acquire() is True
    try:
        assert main(["sweep", "--root", root, "--apply", "--grace", "0"]) == EXIT_LOCKED
    finally:
        holder.release()

    assert "another mediaforge holds" in capsys.readouterr().err
    store = SqliteStateStore(library.state / "mediaforge.db")
    try:
        assert store.get_meta("orphan_scan_next_ts") is None, "no walk was started"
        assert store.get_meta("row_scan_cursor") is None, "no liveness pass ran"
    finally:
        store.close()


def test_a_finished_walk_reports_its_operation_count() -> None:
    result = SweepResult(tree_walked=True, tree_links=12, tree_seconds=2.0, tree_ops=400)

    assert _sweep_lines(result, grace=0) == [
        "no dangling entries",
        "clone-tree walk examined 12 entries (400 file operations, 200/s over 2.0 s)",
    ]


def test_a_walk_without_a_counter_says_only_what_it_saw() -> None:
    result = SweepResult(tree_walked=True, tree_links=12, tree_seconds=2.0)

    assert _sweep_lines(result, grace=0) == [
        "no dangling entries",
        "clone-tree walk examined 12 entries",
    ]


def test_the_liveness_pass_reports_what_it_examined_and_what_it_cost() -> None:
    result = SweepResult(row_folders=160, row_entries=5915, row_seconds=8.0, row_ops=1018)

    assert _sweep_lines(result, grace=0) == [
        "no dangling entries",
        "liveness pass examined 5,915 entries in 160 folders "
        "(1,018 file operations, 127/s over 8.0 s)",
    ]


def test_a_liveness_pass_that_stopped_says_it_continues() -> None:
    result = SweepResult(row_folders=2, row_entries=40, row_continues=True, row_seconds=0.1)

    assert _sweep_lines(result, grace=0) == [
        "no dangling entries",
        "liveness pass examined 40 entries in 2 folders and continues on the next sweep",
    ]


def test_a_superseded_duplicate_is_counted_in_the_summary_line(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """A pass that creates nothing must still say it dropped files.

    ``MCU 3.05 - Thor - Ragnarok (2017)`` and ``Thor - Ragnarok (2017)`` are one
    film in two source folders: the higher resolution is linked and the other is
    superseded. The real run of 2026-12-07 read ``804 files  18 ops  ok`` with no
    counts at all, because every count it did have was on this list.
    """
    library = build_library(tmp_path)
    write(library.shows / "Iron Man (2008)" / "Iron Man (2008) 720p.mkv")
    root = _use(monkeypatch, library)

    assert main(["sync", "--root", root, "--dry-run"]) == EXIT_OK

    out = capsys.readouterr().out
    assert "superseded 1" in out


def test_a_config_that_cannot_work_exits_two(monkeypatch, tmp_path: Path, capsys) -> None:
    for key in ("MF_SOURCE_SHOWS", "MF_SOURCE_ANIME"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MF_CLONE_ROOT", str(tmp_path / "clone"))
    monkeypatch.setenv("MF_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MF_PLUGIN_DIR", str(tmp_path / "plugins"))
    assert main(["sweep", "--root", str(tmp_path), "--apply"]) == EXIT_CONFIG
    assert "MF_SOURCE_" in capsys.readouterr().err


@requires_symlinks
def test_drift_answers_from_the_recorded_signature_without_a_full_pass(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """A restart's question, answered on a real tree: what moved while we were down.

    The comparison must read the record the last reconcile wrote and one walk
    taken now - no plan, no write, no library refresh - and name only the root
    whose files changed.
    """
    library = build_library(tmp_path)
    root = _use(monkeypatch, library)

    assert main(["drift", "--root", root, "--json"]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["roots"] == {
        "shows": "unknown",
        "anime": "unknown",
    }

    assert main(["sync", "--root", root, "--apply"]) == EXIT_OK
    capsys.readouterr()

    assert main(["drift", "--root", root, "--json"]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["roots"] == {
        "shows": "unchanged",
        "anime": "unchanged",
    }

    write(library.anime / "Nana (ITA) (2006)" / "Nana (ITA) (2006) - 002.mp4")
    assert main(["drift", "--root", root, "--json"]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["roots"] == {
        "shows": "unchanged",
        "anime": "changed",
    }


@requires_symlinks
def test_drift_is_not_used_as_a_dry_run(tmp_path: Path, monkeypatch, capsys) -> None:
    """Asking the question must not answer it: nothing under the clone moves."""
    library = build_library(tmp_path)
    root = _use(monkeypatch, library)
    assert main(["sync", "--root", root, "--apply"]) == EXIT_OK
    capsys.readouterr()
    clone_before = sorted(p for p in library.clone.rglob("*"))

    assert main(["drift", "--root", root]) == EXIT_OK

    assert "unchanged" in capsys.readouterr().out
    assert sorted(p for p in library.clone.rglob("*")) == clone_before


def test_watch_is_still_the_old_name_for_the_daemon() -> None:
    """The deployed task runs ``mediaforge watch``; it must keep landing on the loop."""
    args = build_parser().parse_args(["watch"])
    assert args.func is _cmd_daemon
    assert build_parser().parse_args(["daemon"]).func is _cmd_daemon


def test_the_sweep_grace_defaults_to_the_configured_window() -> None:
    assert build_parser().parse_args(["sweep"]).grace is None
    assert build_parser().parse_args(["sweep", "--grace", "0"]).grace == 0.0

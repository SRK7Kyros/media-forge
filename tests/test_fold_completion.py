"""A fold moves a title's rows; the entries it displaced have to go with them."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from mediaforge import fsutil
from mediaforge.cli import main
from mediaforge.exitcodes import EXIT_OK
from mediaforge.fold_completion import FoldCompletion
from mediaforge.state import SqliteStateStore

from .conftest import Fixture, build_library, make_env, requires_symlinks

pytestmark = requires_symlinks

FOLDER = "Death Note (ITA) (2006)"
SOURCE = Path(FOLDER) / f"{FOLDER} - 001.mp4"


def _moved(
    library: Fixture, store: SqliteStateStore
) -> tuple[Path, Path]:
    """Give one source a target inside another title and leave the first entry."""
    row = store.get_link(fsutil.normalise(library.source("anime") / SOURCE))
    assert row is not None
    old = Path(row.target_path)
    mother = library.clone / "Anime" / "Death Note (2000)" / "Season 02"
    mother.mkdir(parents=True)
    new = mother / "Death Note (2000) - S02E01.mp4"
    os.symlink(str(library.source("anime") / SOURCE), str(new))
    store.put_pending(replace(row, target_path=str(new), nfo_path=str(new.with_suffix(".nfo"))))
    return old, new


def test_a_displaced_entry_goes_with_its_nfo_and_its_folder(
    pipeline, library: Fixture
) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    old, new = _moved(library, store)
    nfo = old.with_suffix(".nfo")
    assert fsutil.exists(old) and fsutil.exists(nfo)

    result = FoldCompletion(library.settings, store).run()

    assert result.removed == [fsutil.normalise(old)]
    assert not fsutil.exists(old)
    assert not fsutil.exists(nfo)
    assert not old.parent.parent.exists()
    assert fsutil.exists(new)
    moved = store.get_link(fsutil.normalise(library.source("anime") / SOURCE))
    assert moved is not None and Path(moved.target_path) == new


def test_a_second_run_finds_nothing(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    _moved(library, store)
    FoldCompletion(library.settings, store).run()

    assert FoldCompletion(library.settings, store).run().removed == []


def test_a_dry_run_removes_nothing(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    old, _new = _moved(library, store)

    result = FoldCompletion(library.settings, store, dry_run=True).run()

    assert result.removed == [fsutil.normalise(old)]
    assert fsutil.exists(old)


def test_a_real_file_is_never_removed(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    stray = library.clone / "Anime" / "Stray (2020)" / "Stray (2020) - S01E01.mkv"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"not a link")

    assert FoldCompletion(library.settings, store).run().removed == []
    assert fsutil.exists(stray)


def test_a_link_to_an_untracked_path_is_kept(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    stray = library.clone / "Anime" / "Stray (2020)" / "Stray (2020) - S01E01.mkv"
    stray.parent.mkdir(parents=True)
    os.symlink(str(library.anime / "no-row.mp4"), str(stray))

    result = FoldCompletion(library.settings, store).run()

    assert result.removed == []
    assert result.kept == []
    assert fsutil.exists(stray)


def test_the_entry_the_row_names_is_kept(pipeline, library: Fixture) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    row = store.get_link(fsutil.normalise(library.source("anime") / SOURCE))
    assert row is not None

    assert FoldCompletion(library.settings, store).run().removed == []
    assert fsutil.exists(row.target_path)


def test_an_entry_is_kept_when_the_row_s_new_target_is_missing(
    pipeline, library: Fixture
) -> None:
    pipe, store = pipeline
    pipe.sync(trigger="first")
    old, new = _moved(library, store)
    new.unlink()

    result = FoldCompletion(library.settings, store).run()

    assert result.removed == []
    assert "which is missing" in result.kept[0]
    assert fsutil.exists(old)


def test_sweep_completes_what_a_scoped_sync_left_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    library = build_library(tmp_path)
    for key, value in make_env(
        library.clone,
        library.state,
        {"shows": library.shows, "anime": library.anime},
        MF_JELLYFIN_REFRESH="false",
        MF_SETTLE_SECONDS="0",
        MF_LIVENESS_GRACE_SECONDS="0",
    ).items():
        monkeypatch.setenv(key, value)
    root = str(library.settings.repo_root)
    assert main(["sync", "--root", root, "--apply"]) == EXIT_OK

    store = SqliteStateStore(library.state / "mediaforge.db")
    try:
        old, new = _moved(library, store)
    finally:
        store.close()
    capsys.readouterr()

    assert main(["sweep", "--root", root, "--apply", "--grace", "0", "--json"]) == EXIT_OK

    payload = json.loads(capsys.readouterr().out)
    assert payload["folds"]["removed"] == [fsutil.normalise(old)]
    assert not fsutil.exists(old)
    assert fsutil.exists(new)

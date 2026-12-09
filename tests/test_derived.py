"""A season layout derived from a title's relations, not from its folder name."""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePath

import pytest

from mediaforge import fsutil, naming, nfo
from mediaforge.config import load_settings
from mediaforge.linker import Linker
from mediaforge.models import MediaFile, NfoSpec, Op, PlannedItem, TargetPath
from mediaforge.naming import derived
from mediaforge.pipeline import Pipeline, _scope_plan
from mediaforge.planner import PlanReport
from mediaforge.plugin_api import PlanContext
from mediaforge.plugin_loader import load_plugins
from mediaforge.state import SqliteStateStore

from .conftest import PLUGIN_DIR, Fixture, make_env, requires_symlinks, write


def _document(*entries: dict) -> dict:
    return {"entries": list(entries), "version": 1}


def _entry(**overrides: object) -> dict:
    entry = {
        "folder": "Show 2 (2023)",
        "tmdb": 95479,
        "base": 24,
        "files": 23,
        "seasons": [[1, 47]],
        "specials": [],
    }
    entry.update(overrides)
    return entry


def _records(*entries: dict) -> dict[str, derived.DerivedRecord]:
    return derived.parse(_document(*entries))


def test_positions_walk_the_seasons_by_their_counts() -> None:
    record = _records(_entry(base=0, files=6, seasons=[[1, 4], [2, 3]]))["Show 2 (2023)"]
    assert [record.place(index) for index in range(6)] == [
        (1, 1),
        (1, 2),
        (1, 3),
        (1, 4),
        (2, 1),
        (2, 2),
    ]
    assert record.place(6) is None
    assert record.season_range(2) == (1, 2, 2)


def test_a_window_that_starts_mid_season_continues_its_numbering() -> None:
    record = _records(_entry(base=24))["Show 2 (2023)"]
    assert record.place(0) == (1, 25)
    assert record.place(22) == (1, 47)
    assert record.place(23) is None


def test_the_season_nfo_range_comes_from_the_positions() -> None:
    record = _records(_entry(base=12, files=4, seasons=[[1, 24], [2, 12]]))[
        "Show 2 (2023)"
    ]
    assert record.season_range(1) == (13, 16, 4)
    assert record.season_range(2) is None


def test_a_window_past_the_last_listed_episode_is_refused() -> None:
    with pytest.raises(derived.DerivedError, match="run past"):
        _records(_entry(files=24))


@pytest.mark.parametrize(
    "document",
    [
        [],
        {"entries": {}},
        {"entries": [_entry(folder="")]},
        {"entries": [_entry(tmdb=0)]},
        {"entries": [_entry(base=-1)]},
        {"entries": [_entry(files=0)]},
        {"entries": [_entry(seasons=[])]},
        {"entries": [_entry(seasons=[[0, 10]])]},
        {"entries": [_entry(seasons=[[2, 10], [1, 10]])]},
        {"entries": [_entry(seasons=[[1, 10], [1, 10]])]},
        {"entries": [_entry(pin="yes")]},
        {"entries": [_entry()] + [_entry()]},
    ],
)
def test_a_contradictory_document_is_refused(document: object) -> None:
    with pytest.raises(derived.DerivedError):
        derived.parse(document)


def test_a_missing_file_and_an_unset_path_derive_nothing(tmp_path: Path) -> None:
    assert derived.load(tmp_path / "absent.json") == {}
    assert derived.load(None) == {}


def test_a_broken_file_is_refused_with_the_file_name(tmp_path: Path) -> None:
    path = tmp_path / "anime_derived.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(derived.DerivedError, match="anime_derived.json"):
        derived.load(path)


def test_a_folder_is_found_ignoring_case_and_spacing() -> None:
    records = _records(_entry(folder="Haikyu!!  4  Part 2 (2020)"))
    assert derived.find(records, "haikyu!! 4 part 2 (2020)") is not None
    assert derived.find(records, "Haikyu!! (2014)") is None


def _media(folder: str, name: str, ino: int) -> MediaFile:
    return MediaFile(
        path=Path(folder) / name,
        relpath=PurePath(folder, name),
        size=4096,
        mtime_ns=0,
        dev=1,
        ino=ino,
        root_id="anime",
    )


def _plan(options: dict[str, str], files: tuple[MediaFile, ...]):
    plugin = next(
        entry for entry in load_plugins(PLUGIN_DIR) if entry.plugin_id == "streaming_community"
    )
    assert plugin.ok, plugin.error
    ctx = PlanContext(
        root_id="anime",
        root_path=Path("D:/Shows/animeunity"),
        files=files,
        dirs=(),
        options=options,
    )
    return list(plugin.module.plan(ctx))


def _episodes(folder: str, count: int) -> tuple[MediaFile, ...]:
    return tuple(
        _media(folder, f"{folder} - E{number:02d} 1080p.mkv", number)
        for number in range(1, count + 1)
    )


def _derived_file(tmp_path: Path, *entries: dict) -> str:
    path = tmp_path / "anime_derived.json"
    path.write_text(json.dumps(_document(*entries)), encoding="utf-8")
    return str(path)


def test_a_derived_folder_is_numbered_from_its_window_not_its_ordinal(
    tmp_path: Path,
) -> None:
    folder = "Jujutsu Kaisen 2 (2023)"
    options = {"MF_ANIME_DERIVED": _derived_file(tmp_path, _entry(folder=folder))}
    items = _plan(options, _episodes(folder, 23))
    assert items[0].target.relative == PurePath(folder) / "Season 01" / (
        "Jujutsu Kaisen 2 (2023) - S01E25.mkv"
    )
    assert items[-1].target.relative == PurePath(folder) / "Season 01" / (
        "Jujutsu Kaisen 2 (2023) - S01E47.mkv"
    )


def test_without_a_record_the_folder_ordinal_still_decides(tmp_path: Path) -> None:
    folder = "Jujutsu Kaisen 2 (2023)"
    options = {"MF_ANIME_DERIVED": _derived_file(tmp_path, _entry(folder="Nana (2006)"))}
    files = _episodes(folder, 2) + _episodes("Jujutsu Kaisen (2020)", 2)
    names = sorted(item.target.relative.name for item in _plan(options, files))
    assert names == [
        "Jujutsu Kaisen (2020) - S01E01.mkv",
        "Jujutsu Kaisen (2020) - S01E02.mkv",
        "Jujutsu Kaisen (2020) - S02E01.mkv",
        "Jujutsu Kaisen (2020) - S02E02.mkv",
    ]


def test_a_partial_run_without_a_record_keeps_its_absolute_layout(
    tmp_path: Path,
) -> None:
    folder = "One Piece (ITA) (1999)"
    options = {
        "MF_ANIME_DERIVED": _derived_file(tmp_path, _entry(folder="Nana (2006)")),
    }
    media = _media(folder, f"{folder} - E0385 1080p.mkv", 385)
    items = _plan(options, (media,))
    show_nfo = next(spec for path, spec in items[0].nfos if path.name == "tvshow.nfo")
    assert "tmdbid" not in dict(show_nfo.elements)
    assert items[0].target.relative.parts[0] == "One Piece (1999)"
    assert items[0].target.relative.name.endswith("E385.mkv")


def test_the_tile_owner_states_its_series_id_and_a_merged_part_states_none(
    tmp_path: Path,
) -> None:
    folder = "Jujutsu Kaisen 2 (2023)"
    mother = "Jujutsu Kaisen (2020)"
    document = _derived_file(
        tmp_path,
        _entry(folder=mother, base=0, files=24),
        _entry(folder=folder, tmdb=95479, base=24, files=2, merge_into=mother),
    )
    records = derived.parse(json.loads(Path(document).read_text(encoding="utf-8")))
    assert records[mother].tvshow_tmdb == 95479
    assert records[folder].tvshow_tmdb is None

    items = _plan({"MF_ANIME_DERIVED": document}, _episodes(mother, 2))
    owner = next(spec for path, spec in items[0].nfos if path.name == "tvshow.nfo")
    assert dict(owner.elements) == {"displayorder": "aired", "tmdbid": "95479"}

    merged = _plan(
        {"MF_ANIME_DERIVED": document}, _episodes(folder, 2) + _episodes(mother, 1)
    )
    part = next(
        item for item in merged if item.source.path.parent.name == folder
    )
    assert not [path for path, _spec in part.nfos if path.name == "tvshow.nfo"]

    bare = naming.tvshow_spec(
        None, display_order="absolute", sorttitle=True, empty=False
    )
    assert bare is not None
    assert dict(bare.elements) == {"displayorder": "absolute"}
    assert naming.tvshow_spec(None, display_order=None, sorttitle=True) is None


#: The exact bytes a sync leaves for an unpinned derived title - the file itself,
#: not the plan's opinion of it. ``D:\Media\Jellyfin\Anime\Haikyu!! 4 Part 2
#: (2020)\tvshow.nfo`` measured 2026-12-07 after the guard run.
UNPINNED_TVSHOW = (
    b'<?xml version="1.0" encoding="utf-8"?>\n<tvshow>\n'
    b"  <displayorder>aired</displayorder>\n</tvshow>\n"
)


def test_an_unpinned_derived_title_renders_the_exact_bytes_the_sync_leaves() -> None:
    spec = naming.tvshow_spec(None, display_order="aired", sorttitle=True, empty=True)
    assert spec is not None
    assert nfo.render(spec) == UNPINNED_TVSHOW
    assert (
        nfo.digest(spec)
        == "0a5ce611590aca7bf6152c857053224be7e1640de8442b6504d69a9db4daba27"
    )


def _item(folder: str, name: str, library: str = "anime") -> PlannedItem:
    media = _media(folder, name, 1)
    return PlannedItem(
        source=media,
        target=TargetPath(library, PurePath(folder, "Season 01", name)),
        nfos=(),
        sort_title=None,
        franchise=None,
        order=None,
        plugin_id="animeunity",
    )


def _op(kind: str, path: Path) -> Op:
    return Op(kind, str(path))


def test_a_scoped_plan_keeps_only_the_operations_inside_one_title(library) -> None:
    settings = library.settings
    anime_root = settings.clone_root / settings.library_dirs["anime"]
    shows_root = settings.clone_root / settings.library_dirs["shows"]
    title = anime_root / "Haikyu!! 4 Part 2 (2020)"
    other = anime_root / "Demon Slayer (2019)"
    plan = PlanReport(
        ops=(
            _op("MKDIR", anime_root),
            _op("MKDIR", title / "Season 04"),
            _op("LINK_CREATE", title / "Season 04" / "x.mkv"),
            _op("NFO_WRITE", title / "tvshow.nfo"),
            _op("LINK_CREATE", other / "Season 01" / "y.mkv"),
            _op("NFO_WRITE", shows_root / "Diavoli (2020)" / "tvshow.nfo"),
            _op("DIR_PRUNE", other / "Season 02"),
        ),
        items=(
            _item("Haikyu!! 4 Part 2 (2020)", "x.mkv"),
            _item("Demon Slayer (2019)", "y.mkv"),
        ),
        counts={"scanned": 40, "created": 2},
    )

    scoped, matched = _scope_plan(plan, "haikyu!! 4 part 2 (2020)", settings)

    assert matched
    assert scoped.errors == []
    assert [op.kind for op in scoped.ops] == ["MKDIR", "MKDIR", "LINK_CREATE", "NFO_WRITE"]
    assert scoped.counts == {"scanned": 40, "created": 1, "nfo_written": 1}


def test_a_root_without_the_named_title_plans_no_writes(library) -> None:
    plan = PlanReport(
        ops=(_op("LINK_CREATE", Path("x")),),
        items=(_item("Diavoli (2020)", "x.mkv", library="shows"),),
        counts={"scanned": 1, "created": 1},
    )
    scoped, matched = _scope_plan(plan, "Haikyu!! 4 Part 2 (2020)", library.settings)
    assert not matched
    assert scoped.ops == ()
    assert scoped.counts == {"scanned": 1}


def test_the_pin_is_one_plain_element_jellyfin_reads() -> None:
    spec = naming.tvshow_spec(None, display_order=None, sorttitle=True, tmdb=60863)
    assert spec == NfoSpec(kind="tvshow", elements=(("tmdbid", "60863"),))


def test_the_shipped_document_places_the_derived_title_without_a_pin() -> None:
    records = derived.load(PLUGIN_DIR / "anime_derived.json")
    record = derived.find(records, "Haikyu!! 4 Part 2 (2020)")
    assert record is not None
    assert record.tmdb == 60863
    assert record.pin is False
    assert record.pinned_tmdb is None
    assert [record.place(index) for index in range(record.files)] == [
        (4, episode) for episode in range(14, 26)
    ]


def _dry_pipeline(library):
    store = SqliteStateStore(library.state / "only.db")
    return (
        Pipeline(library.settings, store, Linker(), dry_run=True, plugins=library.plugins),
        store,
    )


def test_only_plans_inside_the_named_title_and_nothing_in_another_root(library) -> None:
    pipe, store = _dry_pipeline(library)
    try:
        report = pipe.sync(trigger="only", only="Diavoli (2020)")
    finally:
        store.close()

    assert report.ok
    by_root = {outcome.root_id: outcome for outcome in report.roots}
    assert by_root["shows"].op_count > 0
    assert by_root["anime"].op_count == 0
    assert all(
        "Diavoli (2020)" in op.target_path for op in by_root["shows"].plan.ops
    )


def test_a_mistyped_only_name_plans_nothing_and_says_so(library) -> None:
    pipe, store = _dry_pipeline(library)
    try:
        report = pipe.sync(trigger="only", only="Diavolo")
    finally:
        store.close()

    assert not report.ok
    assert any("no title in any source root matches" in error for error in report.errors)
    assert all(outcome.op_count == 0 for outcome in report.roots)


def test_only_may_name_the_title_without_its_year(library) -> None:
    pipe, store = _dry_pipeline(library)
    try:
        report = pipe.sync(trigger="only", only="diavoli")
    finally:
        store.close()

    by_root = {outcome.root_id: outcome for outcome in report.roots}
    assert by_root["shows"].scope_matched
    assert by_root["shows"].op_count > 0
    assert by_root["anime"].op_count == 0


HAIKYU_SEASONS = [[1, 25], [2, 25], [3, 10], [4, 25]]
HAIKYU_PARTS = (
    ("Haikyu!! (2014)", 3),
    ("Haikyu!! 2 (2015)", 3),
    ("Haikyu!! 3 (2016)", 3),
    ("Haikyu!! 4 (2020)", 13),
    ("Haikyu!! 4 Part 2 (2020)", 12),
)


def _haikyu_entry(**overrides: object) -> dict:
    return _entry(
        folder="Haikyu!! 4 Part 2 (2020)",
        tmdb=60863,
        base=73,
        files=12,
        seasons=HAIKYU_SEASONS,
        **overrides,
    )


def _write_haikyu_tree(root: Path) -> None:
    for folder, count in HAIKYU_PARTS:
        for number in range(1, count + 1):
            write(root / folder / f"{folder} - E{number:02d} 1080p.mkv")


def _haikyu_library(tmp_path: Path, document: Path) -> Fixture:
    anime = tmp_path / "source-anime"
    _write_haikyu_tree(anime)
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    env = make_env(
        tmp_path / "clone",
        tmp_path / "state",
        {"anime": anime},
        MF_PLUGIN_OVERRIDE_ANIME="streaming_community",
        MF_ANIME_DERIVED=str(document),
    )
    settings = load_settings(repo, environ=env)
    return Fixture(settings, tmp_path / "source-shows", anime, tmp_path / "state")


def _ops(report) -> list[tuple[str, str]]:
    return [
        (op.kind, fsutil.normalise(op.target_path))
        for root in report.roots
        for op in root.plan.ops
    ]


def test_a_merged_record_plans_its_episodes_into_the_mother_tile(tmp_path: Path) -> None:
    options = {
        "MF_ANIME_DERIVED": _derived_file(
            tmp_path,
            _entry(
                folder="Haikyu!! 4 (2020)",
                tmdb=60863,
                base=60,
                files=13,
                seasons=HAIKYU_SEASONS,
            ),
            _haikyu_entry(merge_into="Haikyu!! 4 (2020)"),
        )
    }
    files = tuple(
        media for folder, count in HAIKYU_PARTS for media in _episodes(folder, count)
    )

    items = _plan(options, files)

    part_two = [
        item for item in items if item.source.relpath.parts[0] == "Haikyu!! 4 Part 2 (2020)"
    ]
    mother = [item for item in items if item.source.relpath.parts[0] == "Haikyu!! 4 (2020)"]
    assert [item.target.relative for item in part_two] == [
        PurePath("Haikyu!! (2014)", "Season 04", f"Haikyu!! (2014) - S04E{number:02d}.mkv")
        for number in range(14, 26)
    ]
    assert not [path for item in part_two for path, _spec in item.nfos if path.name == "tvshow.nfo"]
    assert not any(
        item.target.relative.parts[0] == "Haikyu!! 4 Part 2 (2020)" for item in items
    )

    def seasons(items):
        return {
            path: spec
            for item in items
            for path, spec in item.nfos
            if path.name == "season.nfo"
        }

    assert seasons(part_two) == seasons(mother)
    (spec,) = seasons(part_two).values()
    assert dict(spec.elements)["plot"] == "Stagione 4. Episodi dal 1 al 25 (25 episodi)."


def test_a_merged_record_naming_no_sibling_is_refused(tmp_path: Path) -> None:
    options = {
        "MF_ANIME_DERIVED": _derived_file(tmp_path, _haikyu_entry(merge_into="Haikyu!! 9 (2030)"))
    }
    files = tuple(
        media for folder, count in HAIKYU_PARTS for media in _episodes(folder, count)
    )

    with pytest.raises(ValueError, match="Haikyu!! 9"):
        _plan(options, files)


@requires_symlinks
def test_a_scoped_plan_of_a_merged_record_is_what_the_sync_then_does(
    tmp_path: Path,
) -> None:
    before = tmp_path / "before"
    after = tmp_path / "after"
    before.mkdir()
    after.mkdir()
    library = _haikyu_library(tmp_path, _derived_file(before, _haikyu_entry()))
    store = SqliteStateStore(library.state / "mediaforge.db")
    try:
        first = Pipeline(
            library.settings, store, Linker(), dry_run=False, plugins=library.plugins
        ).sync()
    finally:
        store.close()

    assert first.ok
    anime_root = library.clone / library.settings.library_dirs["anime"]
    old_tile = anime_root / "Haikyu!! 4 Part 2 (2020)"
    assert len(list(old_tile.rglob("*.mkv"))) == 12

    env = make_env(
        library.clone,
        library.state,
        {"anime": library.anime},
        MF_PLUGIN_OVERRIDE_ANIME="streaming_community",
        MF_ANIME_DERIVED=_derived_file(
            after, _haikyu_entry(merge_into="Haikyu!! 4 (2020)")
        ),
    )
    merged = load_settings(library.settings.repo_root, environ=env)
    store = SqliteStateStore(library.state / "mediaforge.db")
    try:
        planned = Pipeline(
            merged, store, Linker(), dry_run=True, plugins=library.plugins
        ).sync(root_ids=("anime",), only="Haikyu!! 4 Part 2")
        applied = Pipeline(
            merged, store, Linker(), dry_run=False, plugins=library.plugins
        ).sync(root_ids=("anime",), only="Haikyu!! 4 Part 2")
    finally:
        store.close()

    assert planned.ok, planned.errors
    assert applied.ok, applied.errors
    assert _ops(planned) == _ops(applied)
    assert {op.kind for op in applied.roots[0].plan.ops} >= {"LINK_CREATE", "FILE_PRUNE"}

    season = anime_root / "Haikyu!! (2014)" / "Season 04"
    for number in range(14, 26):
        target = season / f"Haikyu!! (2014) - S04E{number:02d}.mkv"
        source = (
            library.anime
            / "Haikyu!! 4 Part 2 (2020)"
            / f"Haikyu!! 4 Part 2 (2020) - E{number - 13:02d} 1080p.mkv"
        )
        assert fsutil.normalise(os.readlink(target)) == fsutil.normalise(source)
    assert not old_tile.exists()

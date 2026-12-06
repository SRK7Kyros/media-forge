"""One video holding a run of episodes ("multi-episode" files).

The downloader merges a provider arc into a single video and names the run:
``Detective Conan (1996) - E0185-E0188 480p.mkv``. The plugin's label pattern
anchored on a single ``- E<number>``, so every such file missed the episode
branch, ``_absolute_number`` answered ``None`` and ``movie_layout`` gave them all
one target. Measured on the real tree, 2026-12-06: 27 files, 72 labels, 26 with
no link at all, and the 27th a fake ``Detective Conan (1996) (1996)`` movie in
the Movies library pointing at E0172-E0173.

A run is ONE episode: Jellyfin's multi-episode convention puts ``S01E185-E188``
in the name and ``episodenumberend`` in the episode's ``.nfo``, and the item keeps
``IndexNumber``/``IndexNumberEnd``. The NFO is not optional for a four-digit run:
every multi-episode pattern in ``Emby.Naming`` (Jellyfin 12.4.0) caps the first
label at three digits, e.g.
``(?<epnumber>[0-9]{1,3})((-| - )?[xXeE](?<endingepnumber>[0-9]{1,3}))+``, and
Conan reaches 1282. Only the NFO can state that span.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePath

import pytest

from mediaforge.models import MediaFile, NfoSpec, PlannedItem
from mediaforge.plugin_api import PlanContext
from mediaforge.plugin_loader import load_plugins

from .conftest import PLUGIN_DIR

FOLDER = "Detective Conan (1996)"
REAL_TREE = Path(r"D:\Code\streaming-community\content\animeunity") / FOLDER
RANGE_RE = re.compile(r"E(?P<start>\d{1,4})-E?(?P<end>\d{1,4})")

#: The 27 range files on disk on 2026-12-06, so the suite keeps exercising the
#: real shapes on a machine without the downloader's tree (CI included).
REAL_RANGE_NAMES = (
    "Detective Conan (1996) - E0172-E0173 480p.mkv",
    "Detective Conan (1996) - E0185-E0188 480p.mkv",
    "Detective Conan (1996) - E0198-E0199 480p.mkv",
    "Detective Conan (1996) - E0223-E0224 480p.mkv",
    "Detective Conan (1996) - E0235-E0238 480p.mkv",
    "Detective Conan (1996) - E0282-E0285 480p.mkv",
    "Detective Conan (1996) - E0326-E0329 480p.mkv",
    "Detective Conan (1996) - E0367-E0368 480p.mkv",
    "Detective Conan (1996) - E0371-E0375 480p.mkv",
    "Detective Conan (1996) - E0386-E0387 480p.mkv",
    "Detective Conan (1996) - E0414-E0417 480p.mkv",
    "Detective Conan (1996) - E0459-E0463 480p.mkv",
    "Detective Conan (1996) - E0487-E0488 480p.mkv",
    "Detective Conan (1996) - E0491-E0492 480p.mkv",
    "Detective Conan (1996) - E0519-E0522 720p.mkv",
    "Detective Conan (1996) - E0530-E0531 720p.mkv",
    "Detective Conan (1996) - E0532-E0533 720p.mkv",
    "Detective Conan (1996) - E0534-E0535 720p.mkv",
    "Detective Conan (1996) - E0536-E0537 720p.mkv",
    "Detective Conan (1996) - E0562-E0563 720p.mkv",
    "Detective Conan (1996) - E0564-E0565 720p.mkv",
    "Detective Conan (1996) - E0570-E0571 720p.mkv",
    "Detective Conan (1996) - E0572-E0573 720p.mkv",
    "Detective Conan (1996) - E0702-E0703 720p.mkv",
    "Detective Conan (1996) - E0786-E0787 720p.mkv",
    "Detective Conan (1996) - E0857-E0858 720p.mkv",
    "Detective Conan (1996) - E0859-E0860 720p.mkv",
)


def _media(folder: str, name: str, ino: int) -> MediaFile:
    return MediaFile(
        path=Path("D:/Shows/streaming-community") / folder / name,
        relpath=PurePath(folder, name),
        size=4096,
        mtime_ns=0,
        dev=1,
        ino=ino,
        root_id="shows",
    )


def _plan(*media: MediaFile) -> list[PlannedItem]:
    plugin = next(
        entry for entry in load_plugins(PLUGIN_DIR) if entry.plugin_id == "streaming_community"
    )
    assert plugin.ok, plugin.error
    ctx = PlanContext(
        root_id="shows",
        root_path=Path("D:/Shows/streaming-community"),
        files=media,
        dirs=(),
        options={},
    )
    return list(plugin.module.plan(ctx))


def _episode_nfo(item: PlannedItem) -> NfoSpec:
    return next(spec for _path, spec in item.nfos if spec.kind == "episode")


def _expected_target(name: str) -> PurePath:
    match = RANGE_RE.search(name)
    assert match is not None
    start, end = int(match["start"]), int(match["end"])
    return PurePath(
        FOLDER, "Season 01", f"{FOLDER} - S01E{start:02d}-E{end:02d}.mkv"
    )


def test_the_27_real_range_files_each_become_one_episode() -> None:
    items = _plan(
        *(_media(FOLDER, name, ino) for ino, name in enumerate(REAL_RANGE_NAMES, 1))
    )

    assert len(items) == len(REAL_RANGE_NAMES)
    assert {item.target.library for item in items} == {"anime"}
    assert sorted(item.target.relative for item in items) == sorted(
        _expected_target(name) for name in REAL_RANGE_NAMES
    )
    assert len({item.target.relative for item in items}) == len(REAL_RANGE_NAMES)


def test_each_real_range_file_states_its_span_in_the_episode_nfo() -> None:
    items = _plan(
        *(_media(FOLDER, name, ino) for ino, name in enumerate(REAL_RANGE_NAMES, 1))
    )

    for name, item in zip(
        sorted(REAL_RANGE_NAMES),
        sorted(items, key=lambda planned: planned.source.path.name),
        strict=True,
    ):
        match = RANGE_RE.search(name)
        assert match is not None
        elements = dict(_episode_nfo(item).elements)
        assert elements == {
            "season": "1",
            "episode": str(int(match["start"])),
            "episodenumberend": str(int(match["end"])),
        }


def test_no_range_file_lands_in_the_movies_library() -> None:
    items = _plan(
        _media(FOLDER, "Detective Conan (1996) - E0171 480p.mkv", 1),
        _media(FOLDER, "Detective Conan (1996) - E0172-E0173 480p.mkv", 2),
        _media(FOLDER, "Detective Conan (1996) - E0174 480p.mkv", 3),
    )

    assert [item.target.library for item in items] == ["anime", "anime", "anime"]
    assert [item.target.relative.name for item in items] == [
        "Detective Conan (1996) - S01E171.mkv",
        "Detective Conan (1996) - S01E172-E173.mkv",
        "Detective Conan (1996) - S01E174.mkv",
    ]


def test_the_live_folder_plans_every_range_file_on_disk() -> None:
    """The same claim read from the filesystem, not from the snapshot above."""
    if not REAL_TREE.is_dir():
        pytest.skip(f"{REAL_TREE} is not present on this machine")

    names = sorted(
        entry.name
        for entry in REAL_TREE.iterdir()
        if entry.is_file() and RANGE_RE.search(entry.name)
    )
    assert len(names) >= len(REAL_RANGE_NAMES), "the real tree shrank below the snapshot"

    items = _plan(*(_media(FOLDER, name, ino) for ino, name in enumerate(names, 1)))

    assert sorted(item.source.relpath.name for item in items) == names
    assert len({item.target.relative for item in items}) == len(names)
    for item in items:
        assert item.target.library == "anime"
        assert item.target.relative == _expected_target(item.source.relpath.name)
        elements = dict(_episode_nfo(item).elements)
        match = RANGE_RE.search(item.source.relpath.name)
        assert match is not None
        assert elements["episodenumberend"] == str(int(match["end"]))


def test_a_four_digit_run_keeps_its_span_in_the_nfo() -> None:
    """Conan reaches 1282, past the three digits Jellyfin's path parser reads.

    The target still names the run, but only ``episodenumberend`` in the NFO can
    carry the last label; without it the item would end at 1280.
    """
    item = _plan(_media(FOLDER, "Detective Conan (1996) - E1280-E1282 720p.mkv", 1))[0]

    assert item.target.relative == PurePath(
        FOLDER, "Season 01", f"{FOLDER} - S01E1280-E1282.mkv"
    )
    assert dict(_episode_nfo(item).elements) == {
        "season": "1",
        "episode": "1280",
        "episodenumberend": "1282",
    }


def test_a_run_that_crosses_a_season_stops_at_that_seasons_last_episode() -> None:
    """One file is one item, and ``IndexNumberEnd`` cannot leave its season.

    One Piece's season 16 holds 643-692 (the snapshot's counts), so a run that
    starts at 690 and ends at 695 has no representation past 692. The labels are
    still covered by the file; only the item's end is clamped.
    """
    items = _plan(
        _media("One Piece (1999)", "One Piece (1999) 1080p - E0690-E0695.mkv", 1),
    )

    assert items[0].target.relative == PurePath(
        "One Piece (1999)", "Season 16", "One Piece (1999) - S16E690-E692.mkv"
    )
    assert dict(_episode_nfo(items[0]).elements) == {
        "season": "16",
        "episode": "690",
        "episodenumberend": "692",
    }


def test_a_run_inside_one_mapped_season_keeps_both_labels() -> None:
    items = _plan(
        _media("One Piece (1999)", "One Piece (1999) 1080p - E0690-E0691.mkv", 1),
    )

    assert items[0].target.relative == PurePath(
        "One Piece (1999)", "Season 16", "One Piece (1999) - S16E690-E691.mkv"
    )


def test_a_single_label_is_unchanged_by_the_range_branch() -> None:
    item = _plan(_media(FOLDER, "Detective Conan (1996) - E0185 480p.mkv", 1))[0]

    assert item.target.relative == PurePath(
        FOLDER, "Season 01", f"{FOLDER} - S01E185.mkv"
    )
    assert dict(_episode_nfo(item).elements) == {"season": "1", "episode": "185"}


def test_a_backwards_label_is_one_episode_not_a_range() -> None:
    item = _plan(_media(FOLDER, "Detective Conan (1996) - E0185-E0180 480p.mkv", 1))[0]

    assert item.target.relative.name == f"{FOLDER} - S01E185.mkv"
    assert "episodenumberend" not in dict(_episode_nfo(item).elements)

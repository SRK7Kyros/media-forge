"""Between-episodes specials in the streaming-community tree.

The downloader writes ``<Folder> (year) - SP01 1080p.mkv`` for an entry the
provider numbers fractionally (``13.5`` on Fairy Tail: 100 Years Quest, ``7.5``
on Solo Leveling), and those two entries file on TMDb as the show's season-0
episode 1. Measured against Jellyfin 12.4 on 2026-12-07: a ``S01E13.5`` name is
dropped from the library outright, a ``13.5`` in the ``.nfo`` is truncated to 13
and takes the real episode 13's slot, and only ``Season 00`` + ``S00E01`` keeps
the file, numbers it 1 and leaves the numbered run untouched.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePath

from mediaforge.models import MediaFile
from mediaforge.plugin_api import PlanContext
from mediaforge.plugin_loader import load_plugins

from .conftest import PLUGIN_DIR

FOLDER = "Solo Leveling (2024)"
SHOW = PurePath(FOLDER)


def _media(name: str, ino: int, folder: str = FOLDER) -> MediaFile:
    return MediaFile(
        path=Path("D:/Shows/streaming-community") / folder / name,
        relpath=PurePath(folder, name),
        size=4096,
        mtime_ns=0,
        dev=1,
        ino=ino,
        root_id="shows",
    )


def _plan(*media: MediaFile, options: dict[str, str] | None = None):
    plugin = next(
        entry for entry in load_plugins(PLUGIN_DIR) if entry.plugin_id == "streaming_community"
    )
    assert plugin.ok, plugin.error
    ctx = PlanContext(
        root_id="shows",
        root_path=Path("D:/Shows/streaming-community"),
        files=media,
        dirs=(),
        options=options or {},
    )
    return list(plugin.module.plan(ctx))


def test_a_special_lands_in_season_zero_of_its_show() -> None:
    items = _plan(
        _media("Solo Leveling (2024) - E07 1080p.mkv", 7),
        _media("Solo Leveling (2024) - SP01 1080p.mkv", 8),
    )

    assert [item.target.library for item in items] == ["anime", "anime"]
    assert items[1].target.relative == SHOW / "Season 00" / "Solo Leveling (2024) - S00E01.mkv"


def test_the_numbered_run_keeps_every_number_it_had(tmp_path: Path) -> None:
    """The special is added beside the run, never in place of one of its numbers."""
    document = tmp_path / "anime_derived.json"
    document.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": [
                    {
                        "folder": "Nana (2006)",
                        "tmdb": 1,
                        "base": 0,
                        "files": 1,
                        "seasons": [[1, 50]],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    items = _plan(
        _media("Solo Leveling (2024) - E13 1080p.mkv", 13),
        _media("Solo Leveling (2024) - SP01 1080p.mkv", 14),
        _media("Solo Leveling (2024) - E14 1080p.mkv", 15),
        options={"MF_ANIME_DERIVED": str(document)},
    )

    assert [item.target.relative.name for item in items] == [
        "Solo Leveling (2024) - S01E13.mkv",
        "Solo Leveling (2024) - S01E14.mkv",
        "Solo Leveling (2024) - S00E01.mkv",
    ]


def test_a_special_is_never_planned_as_a_movie() -> None:
    """A folder holding only specials is still an anime show, not one film."""
    items = _plan(_media("Solo Leveling (2024) - SP01 1080p.mkv", 1))

    assert len(items) == 1
    assert items[0].target.library == "anime"
    assert items[0].target.relative == SHOW / "Season 00" / "Solo Leveling (2024) - S00E01.mkv"


def test_the_special_states_season_zero_and_its_number_in_the_nfo() -> None:
    items = _plan(_media("Solo Leveling (2024) - SP01 1080p.mkv", 1))

    spec = next(
        spec for path, spec in items[0].nfos if path.name == "Solo Leveling (2024) - S00E01.nfo"
    )
    assert dict(spec.elements) == {"season": "0", "episode": "1"}


def test_the_older_resolution_before_the_label_is_read_the_same_way() -> None:
    items = _plan(_media("Solo Leveling (2024) 1080p - SP01.mkv", 1))

    assert items[0].target.relative == SHOW / "Season 00" / "Solo Leveling (2024) - S00E01.mkv"

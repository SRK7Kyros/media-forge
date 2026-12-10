"""A folder the snapshot files as a film, in the streaming-community tree.

The downloader names a film like an episode (``... - E01 1080p.mkv``), so every
one of them was planned as ``Season 01`` of a one-episode series. Measured on
Jellyfin 12.4 on 2026-12-10 (``docs/anime-mixed-library.md``): in a mixed library
that shape reads as a **Series**, and the shape is decided by the folder, not by
the filename - ``<title>.mkv`` + ``movie.nfo`` with ``<tmdbid>`` is a **Movie**,
and a ``tvshow.nfo`` beside it puts it back to a Series. The identity comes from
the pinned AniBridge snapshot through the derived document, never from a name:
three of the five real tiles carry no ``Movie``/``Film`` in their name.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePath

import pytest

from mediaforge.models import MediaFile
from mediaforge.naming import films
from mediaforge.plugin_api import PlanContext
from mediaforge.plugin_loader import load_plugins

from .conftest import PLUGIN_DIR

LAST_ATTACK = "Attack on Titan - The Last Attack (2024)"
ROAR = "Attack on Titan - The Roar of Awakening (2018)"

#: The id the snapshot holds for ``The Last Attack`` (``tmdb_movie:1333100``).
LAST_ATTACK_TMDB = 1333100


def _media(folder: str, name: str, ino: int) -> MediaFile:
    return MediaFile(
        path=Path("D:/Shows/streaming-community") / folder / name,
        relpath=PurePath(folder, name),
        size=4096,
        mtime_ns=0,
        dev=1,
        ino=ino,
        root_id="animeunity",
    )


def _film(folder: str, *name: str) -> tuple[MediaFile, ...]:
    """The downloader's real shape: one video named ``<folder> - E01 1080p.mkv``."""
    names = name or (f"{folder} - E01 1080p.mkv",)
    return tuple(_media(folder, each, index + 1) for index, each in enumerate(names))


def _plan(*media: MediaFile, options: dict[str, str] | None = None):
    plugin = next(
        entry for entry in load_plugins(PLUGIN_DIR) if entry.plugin_id == "streaming_community"
    )
    assert plugin.ok, plugin.error
    ctx = PlanContext(
        root_id="animeunity",
        root_path=Path("D:/Shows/streaming-community"),
        files=media,
        dirs=(),
        options=options or {},
    )
    return list(plugin.module.plan(ctx))


def _document(tmp_path: Path, **filmed: int) -> Path:
    document = tmp_path / "anime_derived.json"
    document.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": [],
                "films": [{"folder": folder, "tmdb": tmdb} for folder, tmdb in filmed.items()],
            }
        ),
        encoding="utf-8",
    )
    return document


def test_a_film_lands_at_the_tile_root_beside_its_movie_nfo(tmp_path: Path) -> None:
    items = _plan(
        *_film(LAST_ATTACK),
        options={
            "MF_ANIME_DERIVED": str(_document(tmp_path, **{LAST_ATTACK: LAST_ATTACK_TMDB}))
        },
    )

    assert len(items) == 1
    assert items[0].target.library == "anime"
    assert items[0].target.relative == PurePath(LAST_ATTACK) / f"{LAST_ATTACK}.mkv"
    assert [path for path, _spec in items[0].nfos] == [PurePath(LAST_ATTACK) / "movie.nfo"]


def test_the_movie_nfo_pins_the_film_and_claims_no_show(tmp_path: Path) -> None:
    """``<tmdbid>`` is what identifies the item, and a ``tvshow.nfo`` would undo it."""
    items = _plan(
        *_film(LAST_ATTACK),
        options={
            "MF_ANIME_DERIVED": str(_document(tmp_path, **{LAST_ATTACK: LAST_ATTACK_TMDB}))
        },
    )

    spec = dict(items[0].nfos[0][1].elements)
    assert spec == {"tmdbid": str(LAST_ATTACK_TMDB)}
    assert items[0].nfos[0][1].kind == "movie"


def test_the_name_decides_nothing(tmp_path: Path) -> None:
    """``The Roar of Awakening`` names no movie and is one all the same."""
    items = _plan(
        *_film(ROAR),
        options={"MF_ANIME_DERIVED": str(_document(tmp_path, **{ROAR: 492999}))},
    )

    assert items[0].target.relative == PurePath(ROAR) / f"{ROAR}.mkv"


def test_a_folder_the_document_does_not_name_stays_a_season(tmp_path: Path) -> None:
    """The rule is the folder's record, not its shape: an unlisted one is untouched."""
    items = _plan(
        *_film(ROAR),
        options={"MF_ANIME_DERIVED": str(_document(tmp_path, **{LAST_ATTACK: 1}))},
    )

    assert items[0].target.relative == PurePath(ROAR) / "Season 01" / f"{ROAR} - S01E01.mkv"


def test_a_film_and_a_show_in_one_run_keep_their_own_shapes(tmp_path: Path) -> None:
    items = _plan(
        *_film(LAST_ATTACK),
        *_film("Solo Leveling (2024)"),
        options={"MF_ANIME_DERIVED": str(_document(tmp_path, **{LAST_ATTACK: 1}))},
    )

    assert [item.target.relative for item in items] == [
        PurePath(LAST_ATTACK) / f"{LAST_ATTACK}.mkv",
        PurePath("Solo Leveling (2024)") / "Season 01" / "Solo Leveling (2024) - S01E01.mkv",
    ]


def test_a_folder_holding_two_videos_keeps_the_season_layout(tmp_path: Path) -> None:
    """A film is one video: a document that names a folder of two disagrees with the
    disk, and laying both out would put two links at one path."""
    items = _plan(
        *_film(LAST_ATTACK, f"{LAST_ATTACK} - E01 1080p.mkv", f"{LAST_ATTACK} - E02 1080p.mkv"),
        options={"MF_ANIME_DERIVED": str(_document(tmp_path, **{LAST_ATTACK: 1}))},
    )

    assert [item.target.relative for item in items] == [
        PurePath(LAST_ATTACK) / "Season 01" / f"{LAST_ATTACK} - S01E01.mkv",
        PurePath(LAST_ATTACK) / "Season 01" / f"{LAST_ATTACK} - S01E02.mkv",
    ]


def test_the_document_reads_a_folder_case_and_space_insensitively(tmp_path: Path) -> None:
    """A record found by name, as every other document in this tool is read."""
    records = films.parse(
        {"films": [{"folder": "  Attack on Titan - The Last Attack (2024) ", "tmdb": 7}]}
    )

    assert films.find(records, "attack on titan - the last attack (2024)") is not None
    assert films.find(records, None) is None


@pytest.mark.parametrize(
    "document",
    [
        {"films": [{"folder": "", "tmdb": 1}]},
        {"films": [{"folder": "A (2024)", "tmdb": 0}]},
        {"films": [{"folder": "A (2024)", "tmdb": True}]},
        {"films": [{"folder": "A (2024)", "tmdb": 1}, {"folder": "a (2024)", "tmdb": 2}]},
        {"films": "A (2024)"},
    ],
)
def test_a_malformed_films_list_is_refused(document: dict[str, object]) -> None:
    """A document that disagrees with itself is an error, never a silent guess."""
    with pytest.raises(films.FilmsError):
        films.parse(document)


def test_a_document_with_no_films_key_names_no_film() -> None:
    """The layouts document shipped before this had no ``films`` key at all."""
    assert films.parse({"version": 1, "entries": []}) == {}

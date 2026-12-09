"""The measured TheTVDB specials snapshot: it may only add an id, never a place."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mediaforge import tvdb_specials


def _document(**overrides: object) -> dict[str, object]:
    document: dict[str, object] = {
        "version": 1,
        "source": "test",
        "measured": "2026-12-09",
        "episodes": [
            {"tvdb_show": 267440, "season": 4, "episode": 29, "id": 9564553},
        ],
    }
    document.update(overrides)
    return document


def test_the_rows_are_read_by_coordinate() -> None:
    table = tvdb_specials.parse(_document())
    assert table.id_of(267440, 4, 29) == 9564553
    assert table.id_of(267440, 4, 28) is None


def test_the_shipped_snapshot_carries_the_finale_pair() -> None:
    path = Path(__file__).resolve().parent.parent / "plugins" / "anime_specials.json"
    table = tvdb_specials.load(path)
    assert table.id_of(267440, 4, 29) == 9564553
    assert table.id_of(267440, 4, 30) == 9644229
    assert tvdb_specials.document(table) == json.loads(path.read_text(encoding="utf-8"))


def test_an_absent_file_is_an_empty_table(tmp_path: Path) -> None:
    table = tvdb_specials.load(tmp_path / "missing.json")
    assert table.rows == {}
    assert tvdb_specials.load(None) is tvdb_specials.EMPTY


@pytest.mark.parametrize(
    "broken",
    [
        {"version": 2},
        {"measured": "09/12/2026"},
        {"episodes": [{"tvdb_show": 267440, "season": 4, "episode": 29}]},
        {"episodes": [{"tvdb_show": 0, "season": 4, "episode": 29, "id": 1}]},
        {"episodes": [{"tvdb_show": 267440, "season": 0, "episode": 29, "id": 1}]},
    ],
)
def test_a_contradictory_snapshot_is_refused(broken: dict[str, object]) -> None:
    with pytest.raises(tvdb_specials.SpecialsError):
        tvdb_specials.parse(_document(**broken))


def test_a_coordinate_listed_twice_is_refused() -> None:
    row = {"tvdb_show": 267440, "season": 4, "episode": 29, "id": 9564553}
    with pytest.raises(tvdb_specials.SpecialsError):
        tvdb_specials.parse(_document(episodes=[row, row]))

"""Jellyfin's own description of a library, and the check that enforces it.

The reading side is the unit under test: a captured payload goes in, a verdict
comes out. ``FakeClient`` stands in for the HTTP client with parsed refs - the
same objects ``HttpJellyfinClient.libraries()`` hands the command - so neither
a server nor a library is needed to prove the boundary.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mediaforge.cli import main
from mediaforge.config import load_settings
from mediaforge.exitcodes import EXIT_OK, EXIT_PROBLEMS
from mediaforge.jellyfin import ItemRef, LibraryRef, parse_items, parse_virtual_folders
from mediaforge.jellyfin_audit import dangling_items, foreign_locations

SHOWS_ID = "a656b907eb3a73532e40e44b968d0225"
CLONE = r"D:\Media\Jellyfin"
FOREIGN = r"D:\Shows\raiplay"
COLLECTIONS = r"C:\ProgramData\Jellyfin\Server\data\collections"

#: The real 12.4 payload for this host (measured 2026-12-01), byte for byte:
#: Shows has a second location that no clone pass can see. ``Collections`` is
#: Jellyfin's own library and no plugin's business.
_HEAD = (
    b'[{"Name":"Anime","ItemId":"0c41907140d802bb58430fed7e2cd79e",'
    b'"CollectionType":"tvshows","Locations":["D:\\\\Media\\\\Jellyfin\\\\Anime"]},'
    b'{"Name":"Collections","ItemId":"9d7ad6afe9afa2dab1a2f6e00ad28fa6",'
    b'"CollectionType":"boxsets",'
    b'"Locations":["C:\\\\ProgramData\\\\Jellyfin\\\\Server\\\\data\\\\collections"]},'
    b'{"Name":"Movies","ItemId":"f137a2dd21bbc1b99aa5c0f6bf02a805",'
    b'"CollectionType":"movies","Locations":["D:\\\\Media\\\\Jellyfin\\\\Movies"]},'
    b'{"Name":"Shows","ItemId":"a656b907eb3a73532e40e44b968d0225",'
    b'"CollectionType":"tvshows","Locations":['
)
TWO_LOCATIONS = _HEAD + b'"D:\\\\Media\\\\Jellyfin\\\\Shows","D:\\\\Shows\\\\raiplay"]}]'
ONE_LOCATION = _HEAD + b'"D:\\\\Media\\\\Jellyfin\\\\Shows"]}]'


class FakeClient:
    """The three client calls ``jellyfin-check`` makes, answered from memory."""

    def __init__(
        self, libraries: list[LibraryRef], items: dict[str, list[ItemRef]] | None = None
    ) -> None:
        self._libraries = libraries
        self._items = items or {}

    def available(self) -> bool:
        return True

    def libraries(self) -> list[LibraryRef]:
        return list(self._libraries)

    def item_paths(self, library_id: str, **_kwargs: object) -> list[ItemRef]:
        return list(self._items.get(library_id, []))


def _configure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    """A config with no ``.env`` on disk and no tree: only the paths matter."""
    monkeypatch.setenv("MF_CLONE_ROOT", CLONE)
    monkeypatch.setenv("MF_SOURCE_SHOWS", r"D:\Shows")
    monkeypatch.setenv("MF_JELLYFIN_URL", "http://jellyfin.test:8096")
    monkeypatch.setenv("MF_JELLYFIN_API_KEY", "test-key")
    return str(tmp_path)


def _use(monkeypatch: pytest.MonkeyPatch, client: FakeClient) -> None:
    monkeypatch.setattr("mediaforge.cli.HttpJellyfinClient", lambda *a, **k: client)


def test_a_second_location_outside_the_clone_root_fails_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    libraries = parse_virtual_folders(TWO_LOCATIONS)
    shows = next(ref for ref in libraries if ref.name == "Shows")
    assert shows.locations == (CLONE + r"\Shows", FOREIGN)

    _use(monkeypatch, FakeClient(libraries))
    code = main(["jellyfin-check", "--no-ghosts", "--root", _configure(monkeypatch, tmp_path)])

    out = capsys.readouterr().out
    assert FOREIGN in out
    assert "outside the one-way sync" in out
    assert CLONE + r"\Shows" in out
    reported = out.split("locations outside the one-way sync:")[1]
    assert FOREIGN in reported
    assert COLLECTIONS not in reported, "an unmanaged library is not this tool's business"
    assert code == EXIT_PROBLEMS


def test_a_library_whose_only_location_is_the_clone_folder_is_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use(monkeypatch, FakeClient(parse_virtual_folders(ONE_LOCATION)))
    code = main(["jellyfin-check", "--no-ghosts", "--root", _configure(monkeypatch, tmp_path)])

    assert code == EXIT_OK
    assert "outside the one-way sync" not in capsys.readouterr().out


def test_a_library_that_declares_no_location_cannot_be_shown_to_be_the_clone(
    tmp_path: Path,
) -> None:
    settings = load_settings(
        tmp_path,
        environ={"MF_CLONE_ROOT": CLONE, "MF_SOURCE_SHOWS": r"D:\Shows"},
    )
    payload = b'[{"Name":"Shows","ItemId":"x","CollectionType":"tvshows"}]'

    foreign = foreign_locations(settings, parse_virtual_folders(payload), {"shows": "x"})

    assert [entry.actual for entry in foreign] == [""]
    assert foreign[0].library == "shows"


def test_the_ghost_report_lists_the_dead_path_without_changing_the_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    present = tmp_path / "present.mkv"
    present.write_bytes(b"x")
    gone = tmp_path / "gone" / "deleted.mkv"
    items = {
        SHOWS_ID: [
            ItemRef("1", "Still here", "Episode", str(present)),
            ItemRef("2", "Deleted", "Episode", str(gone)),
        ]
    }

    _use(monkeypatch, FakeClient(parse_virtual_folders(ONE_LOCATION), items))
    code = main(["jellyfin-check", "--root", _configure(monkeypatch, tmp_path)])

    out = capsys.readouterr().out
    assert str(gone) in out
    assert "does not resolve" in out
    assert str(present) not in out
    assert "no longer resolves: 1" in out
    assert code == EXIT_OK, "a ghost is a report, not a verdict: --no-ghosts must not matter"


def test_parsing_an_item_list_keeps_only_items_that_name_a_path() -> None:
    payload = (
        b'{"TotalRecordCount":2,"Items":['
        b'{"Id":"1","Name":"Episode","Type":"Episode","Path":"D:\\\\Media\\\\Jellyfin\\\\Shows\\\\a.mkv"},'
        b'{"Id":"2","Name":"Virtual","Type":"BoxSet"}]}'
    )

    parsed = parse_items(payload)

    assert parsed == [
        ItemRef("1", "Episode", "Episode", r"D:\Media\Jellyfin\Shows\a.mkv"),
    ]


def test_dangling_items_judges_the_path_not_the_item_type() -> None:
    items = {
        "shows": [
            ItemRef("1", "Series", "Series", r"D:\Shows\kept"),
            ItemRef("2", "Folder", "Folder", r"D:\Shows\raiplay"),
        ]
    }

    ghosts = dangling_items(items, exists=lambda path: path == r"D:\Shows\kept")

    assert [(ghost.name, ghost.path) for ghost in ghosts] == [("Folder", r"D:\Shows\raiplay")]

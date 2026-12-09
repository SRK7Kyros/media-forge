"""The poster command's contract, with no server and no network.

The three pieces that matter: which folders are targets (only the ones Jellyfin
could not resolve, only inside the clone), which TMDB answer is confident enough
to be that folder's poster, and that an existing poster is never replaced by a
plain run.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from mediaforge import posters
from mediaforge.cli import _cmd_posters, build_parser
from mediaforge.jellyfin import HttpJellyfinClient, LibraryItem, parse_library_items

from .conftest import Fixture, build_library, make_env

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64


def _item(
    name: str, folder: Path, *, kind: str = "Series", providers: tuple[str, ...] = ()
) -> LibraryItem:
    return LibraryItem(
        item_id="0" * 32, name=name, kind=kind, path=str(folder), provider_ids=providers
    )


def _entry(
    name: str,
    *,
    kind: str = "tv",
    year: str = "2019",
    poster: str | None = "/poster.jpg",
    popularity: float = 10.0,
) -> dict:
    entry: dict = {"media_type": kind, "popularity": popularity}
    entry["name" if kind == "tv" else "title"] = name
    entry["first_air_date" if kind == "tv" else "release_date"] = f"{year}-01-01"
    entry["poster_path"] = poster
    return entry


class FakeTmdb:
    """``/search/multi`` answered from a dict keyed by the query it was given."""

    def __init__(self, answers: Mapping[str, list[dict]] | None = None) -> None:
        self.answers = dict(answers or {})
        self.queries: list[str] = []

    def __call__(self, path: str, params: Mapping[str, str]) -> dict:
        assert path == "/search/multi", f"unexpected TMDB path {path}"
        self.queries.append(params["query"])
        return {"results": self.answers.get(params["query"], [])}


def _target(tmp_path: Path, folder_name: str) -> posters.Target:
    folder = tmp_path / folder_name
    folder.mkdir(parents=True, exist_ok=True)
    return posters.Target(library="anime", name=folder_name, folder=folder)


def test_targets_are_only_unresolved_series_and_movies_inside_the_library(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Anime"
    inside = root / "Demon Slayer - Hashira Training Arc (2024)"
    inside.mkdir(parents=True)
    outside = tmp_path / "elsewhere" / "Loose Title (2024)"
    outside.mkdir(parents=True)

    items = [
        _item("Bleach", inside, providers=("Imdb", "Tmdb")),
        _item("Demon Slayer - Hashira Training Arc", inside),
        _item("Loose Title", outside),
        _item("Season 1", inside, kind="Season"),
    ]

    found = posters.targets("anime", items, root)

    assert [(target.library, target.folder) for target in found] == [("anime", inside)]


def test_a_title_folder_that_is_a_link_out_of_the_library_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "Anime"
    root.mkdir()
    physical = tmp_path / "D-Shows" / "Some Show (2020)"
    physical.mkdir(parents=True)
    linked = root / "Some Show (2020)"
    try:
        linked.symlink_to(physical, target_is_directory=True)
    except OSError:
        pytest.skip("this account cannot create symbolic links")

    assert posters.targets("anime", [_item("Some Show", linked)], root) == []


def test_split_year_takes_only_a_trailing_year() -> None:
    assert posters.split_year("Haikyu!! 4 Part 2 (2020)") == ("Haikyu!! 4 Part 2", "2020")
    assert posters.split_year("Bleach") == ("Bleach", "")


def test_the_candidate_ladder_drops_an_arc_suffix_back_to_its_show() -> None:
    ladder = posters.candidates("Haikyu!! Movie - The Dumpster Battle")

    assert ladder[0] == "Haikyu!! Movie - The Dumpster Battle"
    assert "Haikyu!!" in ladder


def test_an_arc_folder_resolves_to_the_show_it_belongs_to(tmp_path: Path) -> None:
    title = "Demon Slayer - Kimetsu no Yaiba Hashira Training Arc"
    target = _target(tmp_path, f"{title} (2024)")
    tmdb = FakeTmdb(
        {
            "Demon Slayer": [_entry("Demon Slayer: Kimetsu no Yaiba", year="2019")],
        }
    )

    outcome = posters.apply(
        [target], fetch_json=tmdb, fetch_bytes=lambda url: JPEG
    )[0]

    assert outcome.status == posters.WROTE
    assert (target.folder / "poster.jpg").read_bytes() == JPEG
    assert tmdb.queries[0] == title, "the full folder name is asked first"
    assert tmdb.queries[-1] == "Demon Slayer", "the ladder ends at the show"
    assert len(tmdb.queries) == 3


def test_an_existing_poster_is_kept_and_tmdb_is_never_asked(tmp_path: Path) -> None:
    target = _target(tmp_path, "Solo Leveling 2 - Arise from the Shadow (2025)")
    (target.folder / "poster.jpg").write_bytes(JPEG)
    tmdb = FakeTmdb({})

    outcome = posters.apply([target], fetch_json=tmdb, fetch_bytes=lambda url: JPEG)[0]

    assert outcome.status == posters.KEPT
    assert tmdb.queries == []


def test_refresh_is_the_only_thing_that_rewrites_a_poster(tmp_path: Path) -> None:
    target = _target(tmp_path, "Solo Leveling 2 - Arise from the Shadow (2025)")
    (target.folder / "poster.jpg").write_bytes(b"an older image")
    tmdb = FakeTmdb({"Solo Leveling": [_entry("Solo Leveling", year="2024")]})

    outcome = posters.apply(
        [target], fetch_json=tmdb, fetch_bytes=lambda url: JPEG, refresh=True
    )[0]

    assert outcome.status == posters.WROTE
    assert (target.folder / "poster.jpg").read_bytes() == JPEG


def test_a_search_with_nothing_related_writes_nothing(tmp_path: Path) -> None:
    target = _target(tmp_path, "Jujutsu Kaisen 3 - The Culling Game Part 1 (2026)")
    title, _ = posters.split_year(target.folder.name)
    tmdb = FakeTmdb(
        {query: [_entry("Totally Different Show")] for query in posters.candidates(title)}
    )

    outcome = posters.apply([target], fetch_json=tmdb, fetch_bytes=lambda url: JPEG)[0]

    assert outcome.status == posters.NO_MATCH
    assert not (target.folder / "poster.jpg").exists()


def test_a_title_tmdb_has_no_poster_for_is_reported_as_such(tmp_path: Path) -> None:
    target = _target(tmp_path, "Bleach (2004)")
    tmdb = FakeTmdb({"Bleach": [_entry("Bleach", year="2004", poster=None)]})

    outcome = posters.apply([target], fetch_json=tmdb, fetch_bytes=lambda url: JPEG)[0]

    assert outcome.status == posters.NO_ART
    assert "no poster" in outcome.detail
    assert not (target.folder / "poster.jpg").exists()


def test_an_error_page_is_never_saved_as_a_poster(tmp_path: Path) -> None:
    target = _target(tmp_path, "Bleach (2004)")
    tmdb = FakeTmdb({"Bleach": [_entry("Bleach", year="2004")]})

    outcome = posters.apply(
        [target], fetch_json=tmdb, fetch_bytes=lambda url: b"<html>not an image</html>"
    )[0]

    assert outcome.status == posters.NO_ART
    assert not (target.folder / "poster.jpg").exists()


def test_the_webp_tmdb_sends_when_it_is_offered_is_refused(tmp_path: Path) -> None:
    """Measured 2026-12-09: the same URL is a JPEG for ``image/jpeg`` and WebP for
    a request that advertises WebP, and the file name is ``poster.jpg`` either way."""
    target = _target(tmp_path, "Bleach (2004)")
    tmdb = FakeTmdb({"Bleach": [_entry("Bleach", year="2004")]})
    webp = b"RIFF" + b"\x00" * 4 + b"WEBP" + b"\x00" * 32

    outcome = posters.apply([target], fetch_json=tmdb, fetch_bytes=lambda url: webp)[0]

    assert outcome.status == posters.NO_ART
    assert "JPEG" in outcome.detail
    assert not (target.folder / "poster.jpg").exists()


def test_a_dry_run_names_the_title_and_downloads_nothing(tmp_path: Path) -> None:
    target = _target(tmp_path, "Bleach (2004)")
    tmdb = FakeTmdb({"Bleach": [_entry("Bleach", year="2004")]})

    def refuse(url: str) -> bytes:
        raise AssertionError("a dry run must not download the image")

    outcome = posters.apply(
        [target], fetch_json=tmdb, fetch_bytes=refuse, dry_run=True
    )[0]

    assert outcome.status == posters.WOULD_WRITE
    assert "Bleach" in outcome.detail
    assert not (target.folder / "poster.jpg").exists()


def test_one_failing_title_does_not_stop_the_run(tmp_path: Path) -> None:
    first = _target(tmp_path, "Bleach (2004)")
    second = _target(tmp_path, "Solo Leveling (2024)")
    calls: list[str] = []

    def flaky(path: str, params: Mapping[str, str]) -> dict:
        calls.append(params["query"])
        if params["query"] == "Bleach":
            raise OSError("TMDB went away")
        return {"results": [_entry("Solo Leveling", year="2024")]}

    outcomes = posters.apply([first, second], fetch_json=flaky, fetch_bytes=lambda url: JPEG)

    assert [outcome.status for outcome in outcomes] == [posters.FAILED, posters.WROTE]
    assert (second.folder / "poster.jpg").read_bytes() == JPEG


def test_provider_ids_are_parsed_from_the_items_payload() -> None:
    payload = json.dumps(
        {
            "Items": [
                {
                    "Id": "1",
                    "Name": "Bleach",
                    "Type": "Series",
                    "Path": "D:\\Media\\Jellyfin\\Anime\\Bleach (2004)",
                    "ProviderIds": {"Tmdb": "30984", "Imdb": "tt0434665"},
                },
                {
                    "Id": "2",
                    "Name": "Jujutsu Kaisen 3 - The Culling Game Part 1",
                    "Type": "Series",
                    "Path": "D:\\Media\\Jellyfin\\Anime\\Jujutsu Kaisen 3 (2026)",
                    "ProviderIds": {},
                },
                {"Id": "3", "Name": "a virtual item with no path"},
            ]
        }
    )

    items = parse_library_items(payload)

    assert [item.provider_ids for item in items] == [("Imdb", "Tmdb"), ()]
    assert items[1].kind == "Series"


def test_the_verb_is_registered_with_its_flags() -> None:
    args = build_parser().parse_args(["posters", "--dry-run", "--library", "anime"])

    assert args.func is _cmd_posters
    assert args.dry_run is True
    assert args.library == "anime"
    assert args.refresh is False


def test_the_command_targets_only_the_library_it_was_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    library: Fixture = build_library(tmp_path)
    env = make_env(
        library.clone,
        library.state,
        {"shows": library.shows, "anime": library.anime},
        MF_JELLYFIN_URL="http://127.0.0.1:1",
        MF_JELLYFIN_API_KEY="not-a-real-key",
        MF_JELLYFIN_LIB_ANIME="a" * 32,
        MF_JELLYFIN_LIB_SHOWS="b" * 32,
        MF_TMDB_API_KEY="c" * 32,
    )
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    anime_folder = library.settings.library_path("anime") / "Nana (2006)"
    anime_folder.mkdir(parents=True)
    shows_folder = library.settings.library_path("shows") / "Diavoli (2020)"
    shows_folder.mkdir(parents=True)
    seen: list[tuple[str, ...]] = []

    def fake_items(self, library_id: str, **kwargs) -> list[LibraryItem]:
        wanted = anime_folder if library_id == "a" * 32 else shows_folder
        return [_item(wanted.name.split(" (")[0], wanted)]

    monkeypatch.setattr(HttpJellyfinClient, "library_items", fake_items)

    def capture(targets, **kwargs):
        seen.append(tuple(target.name for target in targets))
        return [
            posters.Outcome(target, posters.KEPT, "poster.jpg is already there")
            for target in targets
        ]

    monkeypatch.setattr(posters, "apply", capture)

    code = _cmd_posters(
        build_parser().parse_args(
            ["posters", "--root", str(library.settings.repo_root), "--library", "anime"]
        )
    )

    assert code == 0
    assert seen == [("Nana",)]
    assert "1 kept" in capsys.readouterr().out

"""The poster command's contract, with no server and no network.

The pieces that matter: which folders are targets (only the ones Jellyfin could
not resolve, only inside the clone), which season a blank season tile may take
its art from, which TMDB answer is confident enough to be that folder's poster,
and that an existing poster is never replaced by a plain run.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from mediaforge import posters, thumbs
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
    tmdb_id: int = 1429,
) -> dict:
    entry: dict = {"media_type": kind, "popularity": popularity, "id": tmdb_id}
    entry["name" if kind == "tv" else "title"] = name
    entry["first_air_date" if kind == "tv" else "release_date"] = f"{year}-01-01"
    entry["poster_path"] = poster
    return entry


class FakeTmdb:
    """``/search/multi`` from a dict keyed by the query, ``/tv/{id}`` from its own."""

    def __init__(
        self,
        answers: Mapping[str, list[dict]] | None = None,
        shows: Mapping[str, dict] | None = None,
    ) -> None:
        self.answers = dict(answers or {})
        self.shows = dict(shows or {})
        self.images: dict[tuple[str, str], dict] = {}
        self.queries: list[str] = []
        self.paths: list[str] = []

    def __call__(self, path: str, params: Mapping[str, str]) -> dict:
        self.paths.append(path)
        parts = path.strip("/").split("/")
        if parts[0] in ("tv", "movie"):
            if len(parts) == 2:
                return self.shows[parts[1]]
            return self.images.get((parts[0], parts[1]), {})
        assert path == "/search/multi", f"unexpected TMDB path {path}"
        self.queries.append(params["query"])
        return {"results": self.answers.get(params["query"], [])}


def _show(
    name: str,
    seasons: list[tuple[int, str, str, str | None]],
    *,
    poster: str | None = "/show.jpg",
    year: str = "2013",
) -> dict:
    return {
        "name": name,
        "first_air_date": f"{year}-04-07",
        "poster_path": poster,
        "seasons": [
            {"season_number": number, "name": label, "air_date": air, "poster_path": art}
            for number, label, air, art in seasons
        ],
    }


def _season_item(
    name: str,
    folder: Path,
    *,
    index: int,
    series_id: str = "s" * 32,
    has_image: bool = False,
    kind: str = "Season",
) -> LibraryItem:
    return LibraryItem(
        item_id="0" * 31 + "1",
        name=name,
        kind=kind,
        path=str(folder),
        provider_ids=(),
        has_image=has_image,
        series_id=series_id,
        index_number=index,
    )


def _season_target(tmp_path: Path, title: str, index: int, **kwargs) -> posters.Target:
    parent = tmp_path / title
    folder = parent / f"Season {index:02d}"
    folder.mkdir(parents=True, exist_ok=True)
    return posters.Target(library="anime", name=parent.name, folder=folder, season=index, **kwargs)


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


def test_a_season_with_an_image_is_never_a_target(tmp_path: Path) -> None:
    root = tmp_path / "Anime"
    folder = root / "Bleach (2004)" / "Season 01"
    folder.mkdir(parents=True)

    items = [_season_item("Season 1", folder, index=1, has_image=True)]

    assert posters.season_targets("anime", items, root) == []


def test_a_season_without_an_image_is_a_target_that_keeps_its_number_and_show(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Anime"
    folder = root / "Jujutsu Kaisen (2020)" / "Season 02"
    folder.mkdir(parents=True)
    parent = LibraryItem(
        item_id="p" * 32,
        name="Jujutsu Kaisen",
        kind="Series",
        path=str(folder.parent),
        provider_ids=("Tmdb",),
        tmdb_id="95479",
    )
    outside = tmp_path / "elsewhere" / "Some Show (2020)" / "Season 01"
    outside.mkdir(parents=True)

    items = [
        parent,
        _season_item("Season 2", folder, index=2, series_id="p" * 32),
        _season_item("Season 1", outside, index=1),
        _season_item("Season 1", folder.parent / "Season 01", index=1, has_image=True),
    ]

    found = posters.season_targets("anime", items, root)

    assert [(target.folder, target.season, target.series_tmdb) for target in found] == [
        (folder, 2, "95479")
    ]


def test_a_season_folder_that_links_out_of_the_clone_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "Anime"
    root.mkdir()
    physical = tmp_path / "D-Shows" / "Some Show (2020)" / "Season 01"
    physical.mkdir(parents=True)
    linked = root / "Some Show (2020)" / "Season 01"
    linked.parent.mkdir()
    try:
        linked.symlink_to(physical, target_is_directory=True)
    except OSError:
        pytest.skip("this account cannot create symbolic links")

    items = [_season_item("Season 1", linked, index=1)]

    assert posters.season_targets("anime", items, root) == []


def test_a_season_under_a_film_parent_never_borrows_the_film_poster(tmp_path: Path) -> None:
    root = tmp_path / "Anime"
    folder = root / "Haikyu!! Movie - The Dumpster Battle (2024)" / "Season 01"
    folder.mkdir(parents=True)
    parent = LibraryItem(
        item_id="p" * 32,
        name="Haikyu!! Movie - The Dumpster Battle",
        kind="Movie",
        path=str(folder.parent),
        provider_ids=("Tmdb",),
        tmdb_id="1218925",
    )
    items = [parent, _season_item("Season 1", folder, index=1, series_id="p" * 32)]
    tmdb = FakeTmdb()

    target = posters.season_targets("anime", items, root)[0]
    outcome = posters.apply([target], fetch_json=tmdb, fetch_bytes=lambda url: JPEG)[0]

    assert target.film is True
    assert target.series_tmdb == ""
    assert outcome.status == posters.NO_ART
    assert "film" in outcome.detail
    assert tmdb.paths == [], "a film id must never be asked of the tv endpoint"
    assert not (folder / "poster.jpg").exists()


def test_a_season_is_written_the_poster_of_its_own_tmdb_season(tmp_path: Path) -> None:
    target = _season_target(tmp_path, "Attack on Titan - The Final Season (2020)", 1)
    tmdb = FakeTmdb(
        {"Attack on Titan - The Final Season": [_entry("Attack on Titan", year="2013")]},
        {
            "1429": _show(
                "Attack on Titan",
                [
                    (1, "Season 1", "2013-04-07", "/s1.jpg"),
                    (4, "The Final Season", "2020-12-07", "/s4.jpg"),
                ],
            )
        },
    )
    asked: list[str] = []

    outcome = posters.apply(
        [target], fetch_json=tmdb, fetch_bytes=lambda url: asked.append(url) or JPEG
    )[0]

    assert outcome.status == posters.WROTE
    assert asked == [posters.IMAGE_URL.format(path="/s4.jpg")], "never the show's own poster"
    assert (target.folder / "poster.jpg").read_bytes() == JPEG


def test_the_season_a_folder_names_is_chosen_over_the_one_sharing_its_year(
    tmp_path: Path,
) -> None:
    seasons = [
        (1, "Unwavering Resolve Arc", "2019-04-06", "/s1.jpg"),
        (2, "Mugen Train Arc", "2021-10-10", "/s2.jpg"),
        (3, "Entertainment District Arc", "2021-12-05", "/s3.jpg"),
    ]
    show = _show("Demon Slayer: Kimetsu no Yaiba", seasons, year="2019")
    asked: list[str] = []
    for title, expected in (
        ("Demon Slayer - Kimetsu no Yaiba Entertainment District Arc (2021)", "/s3.jpg"),
        ("Demon Slayer - Kimetsu no Yaiba Mugen Train Arc (2021)", "/s2.jpg"),
    ):
        target = _season_target(tmp_path, title, 1)
        tmdb = FakeTmdb({posters.split_year(title)[0]: [_entry(show["name"])]}, {"1429": show})
        posters.apply([target], fetch_json=tmdb, fetch_bytes=lambda url: asked.append(url) or JPEG)
        assert asked[-1].endswith(expected), f"{title} took the wrong season"


def test_a_folder_that_claims_a_season_tmdb_lacks_is_left_blank(tmp_path: Path) -> None:
    """Measured 2026-12-09: TMDB files Solo Leveling as one season, so its folder
    that says "2" has nothing of its own - and season 1's art is not a substitute."""
    target = _season_target(tmp_path, "Solo Leveling 2 - Arise from the Shadow (2025)", 1)
    tmdb = FakeTmdb(
        {"Solo Leveling": [_entry("Solo Leveling", year="2024")]},
        {"1429": _show("Solo Leveling", [(0, "Specials", "2024-02-25", "/s0.jpg"),
                                      (1, "Solo Leveling", "2024-01-05", "/s1.jpg")])},
    )

    outcome = posters.apply([target], fetch_json=tmdb, fetch_bytes=lambda url: JPEG)[0]

    assert outcome.status == posters.NO_ART
    assert not (target.folder / "poster.jpg").exists()


def test_a_resolved_parent_whose_number_tmdb_does_not_list_is_left_blank(
    tmp_path: Path,
) -> None:
    target = _season_target(tmp_path, "Blue Lock (2022)", 2, series_tmdb="131041")
    tmdb = FakeTmdb(
        shows={"131041": _show("BLUE LOCK", [(1, "Season 1", "2022-10-09", "/s1.jpg")])}
    )

    outcome = posters.apply([target], fetch_json=tmdb, fetch_bytes=lambda url: JPEG)[0]

    assert outcome.status == posters.NO_ART
    assert tmdb.paths == ["/tv/131041"], "the server's own id is asked, and nothing else"
    assert not (target.folder / "poster.jpg").exists()


def test_a_season_tmdb_has_no_poster_for_writes_nothing_rather_than_the_show(
    tmp_path: Path,
) -> None:
    target = _season_target(
        tmp_path, "Fairy Tail - 100 Years Quest (2024)", 0, series_tmdb="248947"
    )
    tmdb = FakeTmdb(
        shows={
            "248947": _show(
                "FAIRY TAIL 100 YEARS QUEST",
                [(0, "Specials", "2024-10-06", None), (1, "Season 1", "2024-07-07", "/s1.jpg")],
            )
        }
    )

    outcome = posters.apply([target], fetch_json=tmdb, fetch_bytes=lambda url: JPEG)[0]

    assert outcome.status == posters.NO_ART
    assert "no poster" in outcome.detail
    assert not (target.folder / "poster.jpg").exists()


def test_a_season_poster_that_is_the_show_poster_is_refused(tmp_path: Path) -> None:
    target = _season_target(tmp_path, "Bleach (2004)", 1)
    tmdb = FakeTmdb(
        {"Bleach": [_entry("Bleach", year="2004")]},
        {"1429": _show("Bleach", [(1, "Season 1", "2004-10-05", "/show.jpg")], poster="/show.jpg")},
    )

    outcome = posters.apply([target], fetch_json=tmdb, fetch_bytes=lambda url: JPEG)[0]

    assert outcome.status == posters.NO_ART
    assert "show's own poster" in outcome.detail
    assert not (target.folder / "poster.jpg").exists()


def test_the_folder_year_is_the_last_resort_for_a_season(tmp_path: Path) -> None:
    target = _season_target(tmp_path, "Bleach (2004)", 1)
    tmdb = FakeTmdb(
        {"Bleach": [_entry("Bleach", year="2004")]},
        {
            "1429": _show(
                "Bleach",
                [
                    (1, "Season 1", "2004-10-05", "/s1.jpg"),
                    (2, "Season 2", "2006-01-01", "/s2.jpg"),
                ],
            )
        },
    )
    asked: list[str] = []

    outcome = posters.apply(
        [target], fetch_json=tmdb, fetch_bytes=lambda url: asked.append(url) or JPEG
    )[0]

    assert outcome.status == posters.WROTE
    assert asked[-1].endswith("/s1.jpg")


def test_a_season_folder_that_already_holds_a_poster_is_kept(tmp_path: Path) -> None:
    """The server's ImageTags only catch up on a rescan, so a second run must not
    download the file it wrote a minute ago."""
    target = _season_target(tmp_path, "Attack on Titan - The Final Season (2020)", 1)
    (target.folder / "poster.jpg").write_bytes(JPEG)
    tmdb = FakeTmdb()

    outcome = posters.apply([target], fetch_json=tmdb, fetch_bytes=lambda url: JPEG)[0]

    assert outcome.status == posters.KEPT
    assert tmdb.paths == []


def test_the_season_a_folder_claims_ignores_a_part_number() -> None:
    assert posters.season_ordinal("Haikyu!! 4 Part 2") == 4
    assert posters.season_ordinal("Jujutsu Kaisen 3 - The Culling Game Part 1") == 3
    assert posters.season_ordinal("Attack on Titan - The Final Season Part 2") is None
    assert posters.season_ordinal("Mob Psycho 100") is None


def test_a_season_item_carries_its_image_state_series_and_number() -> None:
    payload = json.dumps(
        {
            "Items": [
                {
                    "Id": "1",
                    "Name": "Season 2",
                    "Type": "Season",
                    "Path": "D:\\Media\\Jellyfin\\Anime\\Jujutsu Kaisen (2020)\\Season 02",
                    "SeriesId": "abc",
                    "IndexNumber": 2,
                    "ProviderIds": {"Tmdb": "1234"},
                },
                {
                    "Id": "2",
                    "Name": "Season 1",
                    "Type": "Season",
                    "Path": "D:\\Media\\Jellyfin\\Anime\\Bleach (2004)\\Season 01",
                    "SeriesId": "abc",
                    "IndexNumber": 1,
                    "ImageTags": {"Primary": "deadbeef"},
                },
            ]
        }
    )

    items = parse_library_items(payload)

    assert [(item.has_image, item.series_id, item.index_number) for item in items] == [
        (False, "abc", 2),
        (True, "abc", 1),
    ]
    assert items[0].tmdb_id == "1234"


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
    assert args.no_frames is False


def test_the_frame_fallback_is_off_when_the_setting_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``MF_ART_FRAME_FALLBACK=false`` and ``--no-frames`` both mean no ffmpeg."""
    from mediaforge import cli

    library: Fixture = build_library(tmp_path)
    seen: list[object] = []

    def capture(targets, **kwargs):
        seen.append(kwargs.get("grab_frame"))
        return [
            posters.Outcome(target, posters.KEPT, "art is already there") for target in targets
        ]

    monkeypatch.setattr(posters, "apply", capture)
    target = posters.Target(library="anime", name="Nana", folder=library.anime)

    cli._art_apply(
        replace(library.settings, art_frames=False),
        [target],
        mirrors=(),
        refresh=False,
        dry_run=False,
    )
    cli._art_apply(
        replace(library.settings, art_frames=True),
        [target],
        mirrors=(),
        refresh=False,
        dry_run=False,
        frames=False,
    )
    cli._art_apply(
        replace(library.settings, art_frames=True),
        [target],
        mirrors=(),
        refresh=False,
        dry_run=False,
    )

    assert seen[0] is None
    assert seen[1] is None
    assert callable(seen[2])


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


# -- mirror, full art set, episodes -------------------------------------------

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def _mirror(files: Mapping[tuple[str, str], bytes]):
    def read(item_id: str, name: str) -> bytes | None:
        return files.get((item_id, name))

    return read


def test_the_mirror_is_asked_first_and_tmdb_is_never_touched(tmp_path: Path) -> None:
    target = _target(tmp_path, "Bleach (2004)")
    target = posters.Target(
        library="anime", name="Bleach", folder=target.folder, item_id="a" * 32
    )

    def refuse(path: str, params: Mapping[str, str]) -> dict:
        raise AssertionError("TMDB must not be asked when the mirror answers")

    outcome = posters.apply(
        [target],
        fetch_json=refuse,
        fetch_bytes=lambda url: (_ for _ in ()).throw(AssertionError("no download")),
        fetch_file=_mirror({("a" * 32, "poster.jpg"): JPEG}),
    )[0]

    assert outcome.status == posters.WROTE
    assert (target.folder / "poster.jpg").read_bytes() == JPEG
    assert outcome.files == (("poster.jpg", posters.MIRROR),)


def test_a_title_takes_every_art_file_and_each_keeps_its_own_source(
    tmp_path: Path,
) -> None:
    target = _target(tmp_path, "The Last Attack (2024)")
    target = posters.Target(
        library="anime",
        name="The Last Attack",
        folder=target.folder,
        item_id="b" * 32,
        film=True,
        tmdb="1333100",
    )
    tmdb = FakeTmdb()
    film = _entry("The Last Attack", kind="movie", year="2024")
    film["backdrop_path"] = "/backdrop.jpg"
    tmdb.shows["1333100"] = film
    tmdb.images[("movie", "1333100")] = {
        "logos": [{"file_path": "/logo.png", "iso_639_1": "en", "vote_average": 5.0}]
    }
    mirrored = {
        ("b" * 32, "poster.jpg"): JPEG,
        ("b" * 32, "landscape.jpg"): JPEG,
    }

    outcome = posters.apply(
        [target],
        fetch_json=tmdb,
        fetch_bytes=lambda url: PNG if url.endswith(".png") else JPEG,
        fetch_file=_mirror(mirrored),
        art=posters.TITLE_ART,
    )[0]

    assert outcome.status == posters.WROTE
    assert dict(outcome.files) == {
        "poster.jpg": posters.MIRROR,
        "backdrop.jpg": posters.TMDB,
        "logo.png": posters.TMDB,
        "landscape.jpg": posters.MIRROR,
    }
    for name in posters.TITLE_ART:
        assert (target.folder / name).is_file()


def test_an_episode_writes_the_thumbnail_its_video_name_asks_for(tmp_path: Path) -> None:
    season = tmp_path / "Bleach (2004)" / "Season 01"
    season.mkdir(parents=True)
    (season / "Bleach (2004) - S01E01.mkv").write_bytes(b"video")
    target = posters.Target(
        library="anime",
        name="Bleach (2004) - S01E01",
        folder=season,
        item_id="c" * 32,
        stem="Bleach (2004) - S01E01",
    )

    outcome = posters.apply(
        [target],
        fetch_json=FakeTmdb(),
        fetch_bytes=lambda url: JPEG,
        fetch_file=_mirror({("c" * 32, "poster.jpg"): JPEG}),
    )[0]

    assert outcome.status == posters.WROTE
    assert outcome.files == (("Bleach (2004) - S01E01-thumb.jpg", posters.MIRROR),)
    assert (season / "Bleach (2004) - S01E01-thumb.jpg").read_bytes() == JPEG
    assert not (season / "poster.jpg").exists(), "an episode never writes a season poster"


# -- the frame fallback -------------------------------------------------------

FRAME_JPEG = thumbs._stamped(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01" + b"1" * 64)


def _episode(tmp_path: Path) -> posters.Target:
    season = tmp_path / "Bleach (2004)" / "Season 01"
    season.mkdir(parents=True, exist_ok=True)
    video = season / "Bleach (2004) - S01E01.mkv"
    video.write_bytes(b"video")
    return posters.Target(
        library="anime",
        name="Bleach (2004) - S01E01",
        folder=season,
        item_id="e" * 32,
        stem=video.stem,
        video=video,
    )


def _shot() -> thumbs.Shot:
    return thumbs.Shot(FRAME_JPEG, thumbs.FRAME_POSITION, 145.3, 1453.3, 1)


def test_an_episode_no_still_exists_for_is_given_a_frame_of_itself(tmp_path: Path) -> None:
    target = _episode(tmp_path)
    asked: list[Path] = []

    def grab(video: Path):
        asked.append(video)
        return _shot()

    outcome = posters.apply(
        [target],
        fetch_json=None,
        fetch_bytes=None,
        fetch_file=_mirror({}),
        grab_frame=grab,
    )[0]

    assert outcome.status == posters.WROTE
    assert asked == [target.video]
    assert outcome.files == (("Bleach (2004) - S01E01-thumb.jpg", posters.FRAME),)
    assert (target.folder / "Bleach (2004) - S01E01-thumb.jpg").read_bytes() == FRAME_JPEG


def test_a_real_still_always_beats_a_frame(tmp_path: Path) -> None:
    target = _episode(tmp_path)

    def refuse(video: Path):
        raise AssertionError("a frame must never be taken when the mirror has a still")

    outcome = posters.apply(
        [target],
        fetch_json=None,
        fetch_bytes=None,
        fetch_file=_mirror({("e" * 32, "poster.jpg"): JPEG}),
        grab_frame=refuse,
    )[0]

    assert outcome.status == posters.WROTE
    assert outcome.files == (("Bleach (2004) - S01E01-thumb.jpg", posters.MIRROR),)


def test_a_frame_thumb_is_not_taken_again_on_the_next_run(tmp_path: Path) -> None:
    target = _episode(tmp_path)
    posters.apply(
        [target],
        fetch_json=None,
        fetch_bytes=None,
        fetch_file=_mirror({}),
        grab_frame=lambda video: _shot(),
    )

    def refuse(video: Path):
        raise AssertionError("a frame thumb already there is not re-cut")

    second = posters.apply(
        [target],
        fetch_json=None,
        fetch_bytes=None,
        fetch_file=_mirror({}),
        grab_frame=refuse,
    )[0]

    assert second.status == posters.KEPT
    assert (target.folder / "Bleach (2004) - S01E01-thumb.jpg").read_bytes() == FRAME_JPEG


def test_a_still_that_appears_later_replaces_the_frame(tmp_path: Path) -> None:
    target = _episode(tmp_path)
    posters.apply(
        [target],
        fetch_json=None,
        fetch_bytes=None,
        fetch_file=_mirror({}),
        grab_frame=lambda video: _shot(),
    )

    def refuse(video: Path):
        raise AssertionError("the mirror answered, so no frame is taken")

    second = posters.apply(
        [target],
        fetch_json=None,
        fetch_bytes=None,
        fetch_file=_mirror({("e" * 32, "poster.jpg"): JPEG}),
        grab_frame=refuse,
    )[0]

    assert second.status == posters.WROTE
    assert second.files == (("Bleach (2004) - S01E01-thumb.jpg", posters.MIRROR),)
    assert (target.folder / "Bleach (2004) - S01E01-thumb.jpg").read_bytes() == JPEG


def test_a_refused_frame_leaves_the_tile_blank(tmp_path: Path) -> None:
    target = _episode(tmp_path)

    outcome = posters.apply(
        [target],
        fetch_json=None,
        fetch_bytes=None,
        fetch_file=_mirror({}),
        grab_frame=lambda video: thumbs.Refusal("every position gave a black frame"),
    )[0]

    assert outcome.status == posters.NO_ART
    assert "every position" in outcome.detail
    assert not list(target.folder.glob("*.jpg"))


def test_a_dry_run_names_the_frame_and_grabs_nothing(tmp_path: Path) -> None:
    target = _episode(tmp_path)

    def refuse(video: Path):
        raise AssertionError("a dry run never runs ffmpeg")

    outcome = posters.apply(
        [target],
        fetch_json=None,
        fetch_bytes=None,
        fetch_file=_mirror({}),
        grab_frame=refuse,
        dry_run=True,
    )[0]

    assert outcome.status == posters.WOULD_WRITE
    assert "frame" in outcome.detail


def test_without_the_fallback_the_episode_stays_blank_as_before(tmp_path: Path) -> None:
    target = _episode(tmp_path)

    outcome = posters.apply(
        [target], fetch_json=None, fetch_bytes=None, fetch_file=_mirror({}), grab_frame=None
    )[0]

    assert outcome.status == posters.NO_ART
    assert outcome.detail == "the image mirror holds no thumbnail for this episode"


def test_a_second_run_writes_nothing_and_asks_nobody(tmp_path: Path) -> None:
    target = _target(tmp_path, "Bleach (2004)")
    target = posters.Target(
        library="anime", name="Bleach", folder=target.folder, item_id="d" * 32
    )
    files = {
        ("d" * 32, name): PNG if name.endswith(".png") else JPEG
        for name in posters.TITLE_ART
    }
    reads: list[str] = []

    def counting(item_id: str, name: str) -> bytes | None:
        reads.append(name)
        return files.get((item_id, name))

    first = posters.apply(
        [target], fetch_json=FakeTmdb(), fetch_bytes=lambda u: JPEG, fetch_file=counting,
        art=posters.TITLE_ART,
    )[0]
    second = posters.apply(
        [target], fetch_json=FakeTmdb(), fetch_bytes=lambda u: JPEG, fetch_file=counting,
        art=posters.TITLE_ART,
    )[0]

    assert first.status == posters.WROTE
    assert second.status == posters.KEPT
    assert len(reads) == len(posters.TITLE_ART), "the second run stats before it reads"


def test_a_name_the_mirror_lacks_is_reported_rather_than_invented(tmp_path: Path) -> None:
    target = _target(tmp_path, "Bleach (2004)")
    target = posters.Target(
        library="anime", name="Bleach", folder=target.folder, item_id="e" * 32
    )

    outcome = posters.apply(
        [target],
        fetch_json=FakeTmdb({"Bleach": [_entry("Bleach", year="2004")]}),
        fetch_bytes=lambda url: JPEG,
        fetch_file=_mirror({("e" * 32, "poster.jpg"): JPEG}),
        art=(posters.POSTER_NAME, posters.LANDSCAPE_NAME),
    )[0]

    assert outcome.status == posters.WROTE
    assert "no image for landscape.jpg" in outcome.detail
    assert (target.folder / "poster.jpg").is_file()
    assert not (target.folder / "landscape.jpg").exists()


def test_a_tile_whose_optional_art_is_gone_is_kept_not_failed(tmp_path: Path) -> None:
    """A film has no ``landscape.jpg`` anywhere, and that must not read as a blank
    tile on every later run: the poster it already holds is the required file."""
    target = _target(tmp_path, "The Last Attack (2024)")
    (target.folder / "poster.jpg").write_bytes(JPEG)

    outcome = posters.apply(
        [target],
        fetch_json=FakeTmdb(),
        fetch_bytes=lambda url: JPEG,
        art=(posters.POSTER_NAME, posters.LANDSCAPE_NAME),
    )[0]

    assert outcome.status == posters.KEPT
    assert "no image for landscape.jpg" in outcome.detail


def test_the_live_metadata_tree_is_the_last_mirror(tmp_path: Path) -> None:
    """An image the server fetched itself lives only there, and an item holding
    it would keep its art as server state - the one thing this pass exists to
    stop. The server states the path; nothing is guessed."""
    from mediaforge import cli

    class Stated:
        def internal_metadata_path(self) -> Path:
            return tmp_path / "metadata"

    class Silent:
        def internal_metadata_path(self) -> None:
            return None

    (tmp_path / "metadata" / "library").mkdir(parents=True)
    settings = replace(build_library(tmp_path).settings, art_mirrors=(tmp_path / "shadow",))

    assert cli._art_mirrors(settings, Stated()) == (
        tmp_path / "shadow",
        tmp_path / "metadata" / "library",
    )
    assert cli._art_mirrors(settings, Silent()) == (tmp_path / "shadow",)


def test_a_mirror_root_that_has_gone_away_is_skipped(tmp_path: Path) -> None:
    live = tmp_path / "live"
    (live / "aa" / ("a" * 32)).mkdir(parents=True)
    (live / "aa" / ("a" * 32) / "poster.jpg").write_bytes(JPEG)

    reader = posters.mirror_reader([tmp_path / "expired", live])
    missing = posters.mirror_reader([tmp_path / "expired"])

    assert reader("a" * 32, "poster.jpg") == JPEG
    assert missing("a" * 32, "poster.jpg") is None
    assert missing("", "poster.jpg") is None


# -- the sync pass -----------------------------------------------------------


def test_a_movie_item_names_its_video_and_is_still_a_tile(tmp_path: Path) -> None:
    """A Series item's ``Path`` is its folder; a Movie item's is the video file
    inside it (measured 2026-12-10). Reading the path as the tile silently
    dropped all five film tiles from the art pass."""
    root = tmp_path / "Anime"
    folder = root / "The Last Attack (2024)"
    folder.mkdir(parents=True)
    video = folder / "The Last Attack (2024).mkv"
    video.write_bytes(b"video")
    item = LibraryItem("f" * 32, "The Last Attack", "Movie", str(video), ())

    found = posters.titles("anime", [item], root)

    assert [target.folder for target in found] == [folder]
    assert found[0].film is True


def test_art_is_skipped_when_it_is_switched_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mediaforge import cli

    library: Fixture = build_library(tmp_path, MF_ART_ENABLED="false", MF_JELLYFIN_API_KEY="k")
    monkeypatch.setattr(
        HttpJellyfinClient, "library_items", lambda *a, **k: pytest.fail("no server read")
    )

    assert cli._art_now(library.settings, None, logging.getLogger("mediaforge.test")) == []


def test_the_sync_pass_targets_titles_seasons_and_episodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One walk of the server's item list covers every kind, so a new episode's
    thumbnail arrives in the same sync that links it."""
    from mediaforge import cli

    library: Fixture = build_library(tmp_path, MF_JELLYFIN_API_KEY="k")
    settings = replace(library.settings, jellyfin_lib_ids={"anime": "a" * 32})
    tile = settings.library_path("anime") / "Nana (2006)"
    season = tile / "Season 01"
    season.mkdir(parents=True)
    (season / "Nana - S01E01.mkv").write_bytes(b"video")

    items = [
        LibraryItem("1" * 32, "Nana", "Series", str(tile), ()),
        LibraryItem(
            "2" * 32, "Season 01", "Season", str(season), (), index_number=1, series_id="1" * 32
        ),
        LibraryItem(
            "3" * 32, "Nana - S01E01", "Episode", str(season / "Nana - S01E01.mkv"), (),
            series_id="1" * 32,
        ),
    ]
    monkeypatch.setattr(HttpJellyfinClient, "library_items", lambda self, *a, **k: items)
    seen: list[str] = []

    def capture(targets, **kwargs):
        for target in targets:
            if target.stem:
                seen.append("episode")
            elif target.season is not None:
                seen.append("season")
            else:
                seen.append("title")
        return [posters.Outcome(target, posters.KEPT, "art is already there") for target in targets]

    monkeypatch.setattr(posters, "apply", capture)

    outcomes = cli._art_now(settings, None, logging.getLogger("mediaforge.test"))

    assert seen == ["title", "season", "episode"]
    assert len(outcomes) == 3

    seen.clear()
    assert cli._art_now(
        settings, None, logging.getLogger("mediaforge.test"), libraries={"movies"}
    ) == []
    assert seen == [], "a library this run did not touch is never walked"

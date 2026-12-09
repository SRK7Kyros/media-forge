"""The reviewed refusal list: a listed refusal stays green, everything else stays red.

Two levels are pinned here.  ``expectations.review`` is the rule itself - matched,
unexpected, changed reason, stale - and the command is the wiring, run for real
against a source tree whose page states no id, so "the refusal still prints" and
"an empty list turns it red" are observed rather than asserted from the code.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mediaforge import anime_layout, expectations, tmdb_structure
from mediaforge.anime_identity import NO_PAGE_ID
from mediaforge.cli import main
from mediaforge.exitcodes import EXIT_OK, EXIT_PROBLEMS

FOLDER = "Titan (2024)"


def refusal(
    folder: str, *, reason: str = NO_PAGE_ID, detail: str | None = None
) -> anime_layout.Row:
    return anime_layout.Row(
        folder,
        None,
        1,
        "refused",
        detail or reason,
        reason=reason,
    )


def test_a_listed_refusal_keeps_the_check_green() -> None:
    listed = (expectations.Expected(FOLDER, NO_PAGE_ID),)
    reviewed = expectations.review((refusal(FOLDER),), listed)
    assert reviewed.expected == listed
    assert reviewed.problems == ()


def test_the_stable_reason_matters_not_the_run_s_evidence() -> None:
    """The detail gains a line per run; the reviewed claim must not move with it."""
    listed = (expectations.Expected(FOLDER, NO_PAGE_ID),)
    row = refusal(FOLDER, detail=f"{NO_PAGE_ID}; a title search found no identity: nothing")
    assert expectations.review((row,), listed).problems == ()


def test_an_unlisted_refusal_is_a_problem() -> None:
    reviewed = expectations.review((refusal("Other (2020)"),), ())
    assert [row.folder for row in reviewed.unmatched] == ["Other (2020)"]
    assert "unexpected refusal" in reviewed.problems[0]


def test_a_changed_reason_is_a_problem() -> None:
    listed = (expectations.Expected(FOLDER, "the snapshot places it nowhere"),)
    reviewed = expectations.review((refusal(FOLDER),), listed)
    assert [entry.folder for entry, _row in reviewed.changed] == [FOLDER]
    assert "still refuses, but for another reason" in reviewed.problems[0]


def test_a_listed_folder_that_no_longer_refuses_is_stale() -> None:
    """The list must describe the run: a resolved folder is a line to remove."""
    listed = (expectations.Expected(FOLDER, NO_PAGE_ID),)
    reviewed = expectations.review((), listed)
    assert [entry.folder for entry in reviewed.stale] == [FOLDER]
    assert "no longer refuses" in reviewed.problems[0]


def test_a_missing_list_reviews_nothing(tmp_path: Path) -> None:
    assert expectations.load(tmp_path / "absent.json") == ()


def test_the_list_is_read_in_file_order(tmp_path: Path) -> None:
    spot = tmp_path / "refusals.json"
    spot.write_text(
        json.dumps(
            {
                "$meta": {"why": "reviewed"},
                "expected": [
                    {"folder": "A (2020)", "reason": "r1"},
                    {"folder": "B (2021)", "reason": "r2"},
                ],
            }
        ),
        encoding="utf-8",
    )
    assert [entry.folder for entry in expectations.load(spot)] == ["A (2020)", "B (2021)"]


@pytest.mark.parametrize(
    "document",
    [
        {
            "expected": [
                {"folder": "A (2020)", "reason": "r"},
                {"folder": "A (2020)", "reason": "r"},
            ]
        },
        {"expected": [{"folder": "A (2020)"}]},
        {"expected": [{"folder": "", "reason": "r"}]},
        {"expected": [{"folder": "A (2020)", "reason": "r", "extra": 1}]},
        {"expected": "A (2020)"},
        {"expected": [], "unexpected": []},
    ],
)
def test_a_malformed_list_is_refused_not_interpreted(
    document: dict[str, object], tmp_path: Path
) -> None:
    spot = tmp_path / "refusals.json"
    spot.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(expectations.ExpectationsError):
        expectations.load(spot)


def test_a_list_that_is_not_json_is_refused(tmp_path: Path) -> None:
    spot = tmp_path / "refusals.json"
    spot.write_text("{", encoding="utf-8")
    with pytest.raises(expectations.ExpectationsError):
        expectations.load(spot)


class StubStructure:
    """TMDB is never needed: the only folder is refused before any show is read."""

    requests = 0
    cached = 0

    def show(self, show_id: int) -> tmdb_structure.Show:
        raise AssertionError(f"no show should be read, asked for {show_id}")


class StubPages:
    """The page states no id and no title, which is what the refusal is about."""

    requests = 0
    cached = 0

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        pass

    def read(self, url: str) -> tuple[None, None, dict[str, object]]:
        return None, None, {}


def _layout_tree(tmp_path: Path) -> Path:
    """A source root, a downloader library and an unpinned snapshot the command can use."""
    source = tmp_path / "source"
    folder = source / FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{FOLDER} - E01 1080p.mkv").write_bytes(b"x")
    library = tmp_path / "library.json"
    library.write_text(
        json.dumps(
            {
                "entries": {
                    f"animeunity/{FOLDER}": {
                        "episodes": [
                            [1, 1, "https://animeunity.cv/anime/10-titan/555", [], None, True]
                        ]
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(
        json.dumps({"$meta": {"schema_version": "3.0.3", "generated_on": "2026-11-22"}}),
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return repo


def _run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    check: bool,
    listed: list[dict[str, str]] | None = None,
) -> tuple[int, str]:
    repo = _layout_tree(tmp_path)
    monkeypatch.setenv("MF_CLONE_ROOT", str(tmp_path / "clone"))
    monkeypatch.setenv("MF_SOURCE_ANIMEUNITY", str(tmp_path / "source"))
    monkeypatch.setattr("mediaforge.cli.anime_identity.Pages", StubPages)
    monkeypatch.setattr(
        "mediaforge.cli.tmdb_structure.client",
        lambda *_args, **_kwargs: StubStructure(),
    )
    listed_path = tmp_path / "refusals.json"
    if listed is not None:
        listed_path.write_text(json.dumps({"expected": listed}), encoding="utf-8")
    out = tmp_path / "derived.json"
    argv = [
        "anime-layout",
        "--root",
        str(repo),
        "--source",
        str(tmp_path / "source"),
        "--library",
        str(tmp_path / "library.json"),
        "--snapshot",
        str(tmp_path / "snapshot.json"),
        "--allow-unpinned",
        "--out",
        str(out),
        "--expectations",
        str(listed_path if listed is not None else tmp_path / "absent.json"),
        "--date",
        "2026-12-09",
    ]
    if check:
        argv.append("--check")
    return main(argv)


def test_the_command_prints_a_listed_refusal_and_exits_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # First run writes the document the check will compare against.
    _run(tmp_path, monkeypatch, check=False, listed=[{"folder": FOLDER, "reason": NO_PAGE_ID}])
    capsys.readouterr()
    code = _run(
        tmp_path, monkeypatch, check=True, listed=[{"folder": FOLDER, "reason": NO_PAGE_ID}]
    )
    text = capsys.readouterr().out
    assert code == EXIT_OK
    assert f"refused  {FOLDER}: {NO_PAGE_ID}" in text
    assert "[expected]" in text


def test_the_command_exits_nonzero_for_an_unlisted_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(tmp_path, monkeypatch, check=False, listed=[])
    capsys.readouterr()
    code = _run(tmp_path, monkeypatch, check=True, listed=[])
    text = capsys.readouterr().out
    assert code == EXIT_PROBLEMS
    assert f"refused  {FOLDER}: {NO_PAGE_ID}" in text
    assert "[unexpected]" in text


def test_the_command_reports_a_stale_line_as_a_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(tmp_path, monkeypatch, check=False, listed=[])
    capsys.readouterr()
    code = _run(
        tmp_path,
        monkeypatch,
        check=True,
        listed=[{"folder": "Other (2020)", "reason": NO_PAGE_ID}],
    )
    text = capsys.readouterr().out
    assert code == EXIT_PROBLEMS
    assert "stale    Other (2020)" in text

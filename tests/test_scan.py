"""The scanner must be cheap, stable and honest about what it skips."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from mediaforge.config import SourceRoot
from mediaforge.models import MediaFile
from mediaforge.scan import Scanner, signature_of

from .conftest import link_dir, write


def _source(path: Path, root_id: str = "shows") -> SourceRoot:
    return SourceRoot(root_id, path)


def test_walks_every_video_and_samples_its_directory(tmp_path: Path) -> None:
    write(tmp_path / "Show (2020)" / "Show (2020) 1080p - S01E01.mkv")
    write(tmp_path / "Show (2020)" / "Show (2020) 1080p - S01E02.mkv")
    write(tmp_path / "Show (2020)" / "Show.json", b"{}")

    scan = Scanner().enumerate_root(_source(tmp_path))
    assert len(scan.files) == 2
    sample = scan.dirs[0]
    assert sample.name == "Show (2020)"
    assert sample.video_count == 2
    assert sample.sidecar_names == ("Show.json",)
    assert len(sample.sample_names) == 2


def test_hidden_directories_and_files_are_skipped(tmp_path: Path) -> None:
    write(tmp_path / ".state" / "index.json", b"{}")
    write(tmp_path / ".hidden.mkv")
    write(tmp_path / "Visible (2020)" / "Visible (2020).mkv")

    scan = Scanner().enumerate_root(_source(tmp_path))
    assert len(scan.files) == 1
    assert scan.files[0].relpath.name == "Visible (2020).mkv"
    assert any(".state" in skipped for skipped in scan.skipped)


def test_exclude_globs_remove_a_directory(tmp_path: Path) -> None:
    write(tmp_path / ".state" / "a.json", b"{}")
    write(tmp_path / "temp" / "half.mkv")
    write(tmp_path / "keep" / "keep.mkv")

    scan = Scanner(("temp",)).enumerate_root(_source(tmp_path))
    assert [media.relpath.as_posix() for media in scan.files] == ["keep/keep.mkv"]


def test_signature_is_stable_and_order_independent() -> None:
    def media(name: str, size: int, mtime: int) -> MediaFile:
        return MediaFile(
            path=Path(name),
            relpath=Path(name),
            size=size,
            mtime_ns=mtime,
            dev=1,
            ino=1,
            root_id="shows",
        )

    one = (media("a.mkv", 1, 10), media("b.mkv", 2, 20))
    two = (media("b.mkv", 2, 20), media("a.mkv", 1, 10))
    assert signature_of(one) == signature_of(two)


def test_signature_changes_on_size_mtime_and_membership() -> None:
    base = [MediaFile(Path("a"), Path("a"), 1, 10, 1, 1, "shows")]
    bigger = [MediaFile(Path("a"), Path("a"), 2, 10, 1, 1, "shows")]
    touched = [MediaFile(Path("a"), Path("a"), 1, 11, 1, 1, "shows")]
    assert len({signature_of(tuple(x)) for x in (base, bigger, touched)}) == 3


def test_detect_context_counts_extensions(tmp_path: Path) -> None:
    write(tmp_path / "A (2020)" / "a.mkv")
    write(tmp_path / "A (2020)" / "b.mp4")
    scanner = Scanner()
    scan = scanner.enumerate_root(_source(tmp_path))
    ctx = scanner.detect_context(scan)
    assert ctx.extension_histogram == {".mkv": 1, ".mp4": 1}
    assert ctx.total_files == 2


def test_a_missing_root_is_an_error_not_an_empty_scan(tmp_path: Path) -> None:
    from mediaforge.scan import ScanError

    with pytest.raises(ScanError):
        Scanner().enumerate_root(_source(tmp_path / "does-not-exist"))


def test_a_title_linked_from_another_place_is_walked_and_keeps_its_real_path(
    tmp_path: Path,
) -> None:
    """A title can live on another volume; the bytes are what the clone links to."""
    external = tmp_path / "external"
    write(external / "Season 01" / "Linked (2020) - S01E01.mkv")
    root = tmp_path / "root"
    root.mkdir()
    if not link_dir(root / "Linked (2020)", external):
        pytest.skip("this host cannot create a directory link")

    scan = Scanner().enumerate_root(_source(root))

    assert [media.relpath.as_posix() for media in scan.files] == [
        "Linked (2020)/Season 01/Linked (2020) - S01E01.mkv"
    ]
    assert scan.files[0].path == external / "Season 01" / "Linked (2020) - S01E01.mkv"
    assert scan.files[0].path.is_file()
    assert scan.unreadable == ()
    assert [sample.relpath.as_posix() for sample in scan.dirs] == ["Linked (2020)"]


def test_a_link_to_an_ancestor_is_refused_instead_of_looping(tmp_path: Path) -> None:
    root = tmp_path / "root"
    write(root / "Plain (2020)" / "Plain (2020).mkv")
    if not link_dir(root / "Loop (2020)", tmp_path):
        pytest.skip("this host cannot create a directory link")

    scan = Scanner().enumerate_root(_source(root))

    assert [media.relpath.as_posix() for media in scan.files] == ["Plain (2020)/Plain (2020).mkv"]
    assert [title.relpath for title in scan.unreadable] == ["Loop (2020)"]
    assert "contains the source root" in scan.unreadable[0].error


def test_a_link_that_stays_inside_the_source_root_is_refused(tmp_path: Path) -> None:
    """An alias would plan the same bytes under two names; keep, do not follow."""
    write(tmp_path / "Show (2020)" / "Show (2020).mkv")
    if not link_dir(tmp_path / "Alias (2020)", tmp_path / "Show (2020)"):
        pytest.skip("this host cannot create a directory link")

    scan = Scanner().enumerate_root(_source(tmp_path))

    assert [media.relpath.as_posix() for media in scan.files] == ["Show (2020)/Show (2020).mkv"]
    assert [title.relpath for title in scan.unreadable] == ["Alias (2020)"]
    assert "inside the source root" in scan.unreadable[0].error


def test_two_links_to_one_title_are_walked_once(tmp_path: Path) -> None:
    external = tmp_path / "external"
    write(external / "video.mkv")
    root = tmp_path / "root"
    root.mkdir()
    if not link_dir(root / "A (2020)", external) or not link_dir(root / "B (2020)", external):
        pytest.skip("this host cannot create a directory link")

    scan = Scanner().enumerate_root(_source(root))

    assert [media.relpath.as_posix() for media in scan.files] == ["A (2020)/video.mkv"]
    assert [title.relpath for title in scan.unreadable] == ["B (2020)"]
    assert "already visited as" in scan.unreadable[0].error


def test_a_title_whose_target_is_away_is_reported_not_dropped(tmp_path: Path) -> None:
    external = tmp_path / "external"
    external.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    if not link_dir(root / "Away (2020)", external):
        pytest.skip("this host cannot create a directory link")
    external.rmdir()

    scan = Scanner().enumerate_root(_source(root))

    assert scan.files == ()
    assert [title.relpath for title in scan.unreadable] == ["Away (2020)"]
    assert scan.unreadable[0].error
    assert any("Away (2020)" in skipped for skipped in scan.skipped)


def test_a_title_linked_with_a_symbolic_link_is_walked_the_same_way(tmp_path: Path) -> None:
    """The other shape of the same thing: a directory symlink rather than a junction."""
    external = tmp_path / "external"
    write(external / "Season 01" / "Symlinked (2020) - S01E01.mkv")
    root = tmp_path / "root"
    root.mkdir()
    try:
        os.symlink(str(external), str(root / "Symlinked (2020)"), target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this host cannot create a directory symbolic link")

    scan = Scanner().enumerate_root(_source(root))

    assert [media.relpath.as_posix() for media in scan.files] == [
        "Symlinked (2020)/Season 01/Symlinked (2020) - S01E01.mkv"
    ]
    assert scan.files[0].path == external / "Season 01" / "Symlinked (2020) - S01E01.mkv"
    assert scan.unreadable == ()


def test_a_dangling_symbolic_link_is_reported_rather_than_dropped(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    try:
        os.symlink(str(tmp_path / "gone"), str(root / "Gone (2020)"), target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this host cannot create a directory symbolic link")

    scan = Scanner().enumerate_root(_source(root))

    assert scan.files == ()
    assert [title.relpath for title in scan.unreadable] == ["Gone (2020)"]


def test_an_unreadable_title_does_not_stop_the_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(tmp_path / "Locked (2020)" / "Locked (2020).mkv")
    write(tmp_path / "Open (2020)" / "Open (2020).mkv")
    locked = tmp_path / "Locked (2020)"
    real_scandir = os.scandir

    def refusing(path: object = ".") -> object:
        if Path(str(path)) == locked:
            raise PermissionError(13, "Permission denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", refusing)

    scan = Scanner().enumerate_root(_source(tmp_path))

    assert [media.relpath.as_posix() for media in scan.files] == ["Open (2020)/Open (2020).mkv"]
    assert [title.relpath for title in scan.unreadable] == ["Locked (2020)"]
    assert "Permission denied" in scan.unreadable[0].error


def test_a_plain_title_keeps_its_logical_path(tmp_path: Path) -> None:
    write(tmp_path / "Plain (2020)" / "Season 01" / "Plain (2020) - S01E01.mkv")

    scan = Scanner().enumerate_root(_source(tmp_path))

    media = scan.files[0]
    assert media.path == tmp_path / "Plain (2020)" / "Season 01" / "Plain (2020) - S01E01.mkv"
    assert media.path == scan.root_path / media.relpath
    assert scan.unreadable == ()

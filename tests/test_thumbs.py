"""The frame fallback: where it lands, what it refuses, and what it marks."""

from __future__ import annotations

from pathlib import Path

import pytest

from mediaforge import thumbs

#: A JPEG with a well-formed APP0 head, so the marker placement can be asserted.
JPEG = b"\xff\xd8" + b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + b"\x00" * 64
DARK = {"YMIN": 0, "YAVG": 4, "YMAX": 9}
FLAT = {"YMIN": 120, "YAVG": 128, "YMAX": 124}
SCENE = {"YMIN": 0, "YAVG": 116, "YMAX": 247}


def _report(stats: dict[str, float]) -> str:
    lines = [f"lavfi.signalstats.{key}={value}" for key, value in stats.items()]
    return "\n".join(lines) + "\n"


class FakeFfmpeg:
    """Answers ffprobe once and each ``-ss`` with the stats it was handed."""

    def __init__(self, stats: list[dict[str, float]], duration: float = 1453.3) -> None:
        self.stats = stats
        self.duration = duration
        self.seeks: list[float] = []
        self.images: list[Path] = []

    def __call__(self, args) -> tuple[int, str, str]:
        if args[0] == "ffprobe":
            return 0, f"{self.duration}\n", ""
        seek = float(args[args.index("-ss") + 1])
        self.seeks.append(seek)
        stats = self.stats[min(len(self.seeks), len(self.stats)) - 1]
        out = args[args.index("-y") + 1]
        Path(out).write_bytes(JPEG)
        self.images.append(Path(out))
        return 0, _report(stats), ""


@pytest.fixture
def video(tmp_path: Path) -> Path:
    found = tmp_path / "Bleach (2004) - S01E01.mkv"
    found.write_bytes(b"video")
    return found


def test_the_frame_is_taken_a_tenth_of_the_way_in(video: Path) -> None:
    run = FakeFfmpeg([SCENE], duration=1000.0)

    shot = thumbs.grab(video, ffmpeg="ffmpeg", ffprobe="ffprobe", run=run)

    assert isinstance(shot, thumbs.Shot)
    assert run.seeks == [100.0]
    assert shot.position == thumbs.FRAME_POSITION
    assert shot.seconds == 100.0


def test_a_black_frame_is_refused_and_the_next_position_tried(video: Path) -> None:
    run = FakeFfmpeg([DARK, SCENE])

    shot = thumbs.grab(video, ffmpeg="ffmpeg", ffprobe="ffprobe", run=run)

    assert isinstance(shot, thumbs.Shot)
    assert len(run.seeks) == 2
    assert shot.position == thumbs.FRAME_RETRIES[0]
    assert shot.tries == 2


def test_a_uniform_frame_is_refused_too(video: Path) -> None:
    run = FakeFfmpeg([FLAT, SCENE])

    shot = thumbs.grab(video, ffmpeg="ffmpeg", ffprobe="ffprobe", run=run)

    assert isinstance(shot, thumbs.Shot)
    assert run.seeks[0] == pytest.approx(thumbs.FRAME_POSITION * 1453.3, abs=0.1)


def test_nothing_usable_anywhere_is_a_refusal_and_writes_no_tile(video: Path) -> None:
    run = FakeFfmpeg([DARK])

    shot = thumbs.grab(video, ffmpeg="ffmpeg", ffprobe="ffprobe", run=run)

    assert isinstance(shot, thumbs.Refusal)
    assert "black or uniform" in shot.reason
    assert len(run.seeks) == 1 + len(thumbs.FRAME_RETRIES)
    assert not list(video.parent.glob("*.jpg")), "no frame file is left behind"


def test_a_video_with_no_video_stream_is_refused_before_any_seek(video: Path) -> None:
    run = FakeFfmpeg([SCENE], duration=0.0)

    shot = thumbs.grab(video, ffmpeg="ffmpeg", ffprobe="ffprobe", run=run)

    assert isinstance(shot, thumbs.Refusal)
    assert "runtime" in shot.reason
    assert run.seeks == []


def test_an_unreadable_video_is_named_not_guessed(video: Path) -> None:
    def broken(args) -> tuple[int, str, str]:
        return 1, "", "Invalid data found when processing input\n"

    shot = thumbs.grab(video, ffmpeg="ffmpeg", ffprobe="ffprobe", run=broken)

    assert isinstance(shot, thumbs.Refusal)
    assert "cannot be read" in shot.reason


def test_a_video_that_is_not_there_is_refused(tmp_path: Path) -> None:
    shot = thumbs.grab(
        tmp_path / "gone.mkv", ffmpeg="ffmpeg", ffprobe="ffprobe", run=FakeFfmpeg([])
    )

    assert isinstance(shot, thumbs.Refusal)
    assert "not a file" in shot.reason


def test_a_missing_ffmpeg_is_answered_once_for_the_whole_run(video: Path) -> None:
    calls: list[str] = []

    def absent(args) -> tuple[int, str, str]:
        calls.append(args[0])
        raise FileNotFoundError(args[0])

    read = thumbs.grabber(ffmpeg="ffmpeg", ffprobe="ffprobe", run=absent)

    first = read(video)
    second = read(video)

    assert isinstance(first, thumbs.Refusal)
    assert isinstance(second, thumbs.Refusal)
    assert first.reason == second.reason
    assert calls == ["ffprobe"], "the second episode must not spawn anything"


def test_a_frame_thumb_is_marked_and_a_still_is_not(tmp_path: Path) -> None:
    frame = tmp_path / "a-thumb.jpg"
    still = tmp_path / "b-thumb.jpg"
    frame.write_bytes(thumbs._stamped(JPEG))
    still.write_bytes(JPEG)

    assert thumbs.is_frame(frame)
    assert not thumbs.is_frame(still)
    assert frame.read_bytes()[2:4] != b"\xff\xfe", "the marker goes after APP0, not after SOI"
    assert frame.read_bytes().startswith(b"\xff\xd8\xff\xe0")


def test_the_marker_does_not_disturb_the_jpeg_at_all(tmp_path: Path) -> None:
    left = thumbs._stamped(JPEG)
    right = thumbs._stamped(left)

    assert left == right, "stamping twice must not add a second segment"
    assert left[:2] == JPEG[:2]
    assert left.endswith(JPEG[20:]), "the image data is byte-for-byte what ffmpeg wrote"

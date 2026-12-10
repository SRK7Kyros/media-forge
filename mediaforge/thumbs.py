"""A thumbnail taken out of the episode's own video, for one no still covers.

Measured 2026-12-10: 463 of the 5 126 anime episodes have no still anywhere - the
art mirror holds no image for them and TMDB has none for that era - so their tile
stays blank and an episode that is relinked arrives with none. For those the
episode is the only source of a picture: one frame, at a fixed position, written
as the ``<stem>-thumb.jpg`` every other thumbnail is.

This module only produces the bytes. Nothing here decides *whether* a frame is
wanted - :mod:`mediaforge.posters` asks for one only after the mirror and TMDB
both came back empty, so a real still always wins - and nothing here writes into
the clone: the caller stores the bytes the way it stores every other image.

A frame is not a still. A black frame or a uniform one carries nothing, so the
frame is measured before it is handed over and the position moved on when it
carries nothing; a video that cannot be read, holds no video stream or gives no
usable frame anywhere is refused, and the tile stays blank - the answer it had
before this existed, never a black tile.

The frame also carries a marker, because a still and a frame must not be treated
the same on the next run: a frame may be replaced the moment a real still appears
(``posters`` re-asks the mirror for one), while a still is never overwritten by a
frame. The marker is a JPEG ``COM`` segment, which every reader ignores and the
file itself remembers, so no side table has to survive beside the clone.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

#: Where in the episode the frame is taken from, as a fraction of its own
#: runtime. 10 % is past the cold open of a 24-minute episode (measured
#: 2026-12-10 on Dragon Ball Z S01E100: 145 s of 1 453 s, past the title card)
#: and still inside a 12-minute short. A fraction rather than a second count, so
#: a short episode and a long one are framed the same way.
FRAME_POSITION = 0.10
#: The positions tried after that one, in order, when the frame there carries
#: nothing (a black frame between scenes, a fade, a solid card). Measured
#: 2026-12-10 on Dragon Ball Z S01E100: 10 % gave a scene, 35 % gave a black
#: frame, 45 % gave the next scene. Seven rungs cover a 24-minute episode.
FRAME_RETRIES = (0.18, 0.26, 0.35, 0.45, 0.60, 0.75)
#: The frame is written 640 wide, which is what a Jellyfin episode tile shows;
#: never enlarged, so a 480p episode keeps its own size.
FRAME_WIDTH = 640
#: ``-q:v 3``: the still is ~40 KB at 640 wide, indistinguishable from the
#: mirrors' own episode posters at tile size.
FRAME_QUALITY = "3"
#: Mean luma (0-255) below which a frame is black.
FRAME_BLACK_LUMA = 24.0
#: ``max - min`` luma below which a frame is uniform: a solid card, a fade.
FRAME_UNIFORM_SPREAD = 12.0
#: How close to the end a position may fall; a seek to the exact last frame of a
#: file often decodes nothing.
FRAME_TAIL_MARGIN_S = 2.0
FRAME_TIMEOUT_S = 120.0
#: The COM segment a frame thumb carries and a still does not.
FRAME_MARK = b"media-forge frame"

#: ``(returncode, stdout, stderr)`` for one command line, so a test can answer
#: without an ffmpeg on PATH.
Command = Callable[[Sequence[str]], tuple[int, str, str]]


@dataclass(frozen=True, slots=True)
class Shot:
    """One usable frame: the bytes to write, and where they came from."""

    data: bytes
    position: float
    seconds: float
    duration: float
    tries: int

    def describe(self) -> str:
        return (
            f"a frame at {self.seconds:.0f}s of {self.duration:.0f}s "
            f"({self.position:.0%}, try {self.tries})"
        )


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why no frame could be had. A blank tile, never a black one."""

    reason: str


GrabFrame = Callable[[Path], Shot | Refusal]


def default_run(args: Sequence[str], *, timeout_s: float = FRAME_TIMEOUT_S) -> tuple[int, str, str]:
    """Run one command with no window, no shell and a deadline."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    finished = subprocess.run(  # noqa: S603 - a fixed argv, never a shell string
        list(args),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        creationflags=flags,
        check=False,
    )
    return finished.returncode, finished.stdout or "", finished.stderr or ""


def grab(
    video: Path,
    *,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
    run: Command | None = None,
    positions: Sequence[float] = (FRAME_POSITION, *FRAME_RETRIES),
) -> Shot | Refusal:
    """One frame out of ``video``, or the reason there is none.

    ``positions`` are fractions of the runtime, tried in order: the first frame
    that is neither black nor uniform wins, and one that is either is stepped
    over rather than written.
    """
    execute = run or default_run
    duration, why = _duration(video, ffprobe, execute)
    if duration is None:
        return Refusal(why)
    black: list[str] = []
    for tries, position in enumerate(positions, start=1):
        seconds = _seconds(duration, position)
        data, stats = _frame(video, seconds, ffmpeg, execute)
        if data is None:
            return Refusal(stats)
        luma, spread = stats
        if luma < FRAME_BLACK_LUMA or spread < FRAME_UNIFORM_SPREAD:
            black.append(f"{position:.0%}: luma {luma:.0f}, spread {spread:.0f}")
            continue
        return Shot(_stamped(data), position, seconds, duration, tries)
    return Refusal("no position gave a usable frame (" + "; ".join(black) + " is black or uniform)")


def grabber(
    *,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
    run: Command | None = None,
) -> GrabFrame:
    """A reader for one run: a missing ffmpeg is answered once, not per episode.

    A machine without ffmpeg on its PATH must not fail 463 times, so the first
    ``FileNotFoundError`` latches every later call into the same refusal.
    """
    missing = ""

    def read(video: Path) -> Shot | Refusal:
        nonlocal missing
        if missing:
            return Refusal(missing)
        try:
            return grab(video, ffmpeg=ffmpeg, ffprobe=ffprobe, run=run)
        except FileNotFoundError:
            missing = f"{ffmpeg} is not on PATH, so no frame can be taken"
            return Refusal(missing)
        except subprocess.TimeoutExpired:
            return Refusal(f"{video.name}: ffmpeg did not answer within {FRAME_TIMEOUT_S:.0f}s")
        except OSError as exc:
            missing = f"cannot run {ffmpeg}: {exc}"
            return Refusal(missing)

    return read


def is_frame(path: Path) -> bool:
    """True when this thumb was taken from a frame, so a still may replace it."""
    try:
        with path.open("rb") as handle:
            return FRAME_MARK in handle.read(2048)
    except OSError:
        return False


def _stamped(data: bytes) -> bytes:
    """``data`` with the frame marker in a COM segment Jellyfin ignores."""
    if not data.startswith(b"\xff\xd8\xff") or FRAME_MARK in data[:2048]:
        return data
    at = _after_app0(data)
    payload = FRAME_MARK
    return data[:at] + b"\xff\xfe" + (len(payload) + 2).to_bytes(2, "big") + payload + data[at:]


def _after_app0(data: bytes) -> int:
    """Where a COM segment may go: after SOI, and after the JFIF APP0 if present."""
    if data[2:4] != b"\xff\xe0" or len(data) < 6:
        return 2
    return 2 + 2 + int.from_bytes(data[4:6], "big")


def _seconds(duration: float, position: float) -> float:
    latest = max(duration - FRAME_TAIL_MARGIN_S, 0.0)
    return min(max(duration * position, 0.0), latest)


def _duration(video: Path, ffprobe: str, run: Command) -> tuple[float | None, str]:
    """The runtime in seconds, or the reason there is nothing to frame."""
    if not video.is_file():
        return None, f"{video.name} is not a file, so no frame can be taken"
    code, out, err = run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "format=duration",
            "-of",
            "default=nw=1:nk=1",
            str(video),
        ]
    )
    if code != 0:
        said = (err or out).strip().splitlines()
        return None, f"{video.name} cannot be read: {said[0] if said else f'exit {code}'}"
    if not out.strip():
        return None, f"{video.name} holds no video stream"
    try:
        duration = float(out.strip().splitlines()[0])
    except ValueError:
        return None, f"{video.name}: ffprobe gave no runtime ({out.strip()[:40]!r})"
    if duration <= 0:
        return None, f"{video.name}: ffprobe gave a runtime of {duration:g}s"
    return duration, ""


def _frame(
    video: Path, seconds: float, ffmpeg: str, run: Command
) -> tuple[bytes | None, tuple[float, float] | str]:
    """One frame at ``seconds`` and its luma, or the failure that stopped it."""
    handle, path = tempfile.mkstemp(prefix="mediaforge-frame-", suffix=".jpg")
    os.close(handle)
    target = Path(path)
    try:
        code, out, err = run(
            [
                ffmpeg,
                "-hide_banner",
                "-nostats",
                "-v",
                "error",
                "-ss",
                f"{seconds:.3f}",
                "-i",
                str(video),
                "-map",
                "0:v:0",
                "-frames:v",
                "1",
                "-vf",
                (
                    "trim=end_frame=1,signalstats,metadata=print:file=-,"
                    f"scale='min({FRAME_WIDTH},iw)':-2"
                ),
                "-q:v",
                FRAME_QUALITY,
                "-y",
                str(target),
            ]
        )
        if code != 0:
            said = (err or out).strip().splitlines()
            return None, f"{video.name} at {seconds:.0f}s: {said[0] if said else f'exit {code}'}"
        try:
            data = target.read_bytes()
        except OSError as exc:
            return None, f"{video.name} at {seconds:.0f}s: {exc}"
        if not data.startswith(b"\xff\xd8\xff"):
            return None, f"{video.name} at {seconds:.0f}s: ffmpeg wrote no JPEG"
        stats = _luma(out)
        if stats is None:
            return None, f"{video.name} at {seconds:.0f}s: no luma in ffmpeg's answer"
        return data, stats
    finally:
        try:
            target.unlink()
        except OSError:
            pass


def _luma(report: str) -> tuple[float, float] | None:
    """``(mean, max - min)`` luma of the one frame the chain printed."""
    wanted = {
        "YAVG": "lavfi.signalstats.YAVG=",
        "YMIN": "lavfi.signalstats.YMIN=",
        "YMAX": "lavfi.signalstats.YMAX=",
    }
    found: dict[str, float] = {}
    for line in report.splitlines():
        for key, prefix in wanted.items():
            if key in found or not line.strip().startswith(prefix):
                continue
            try:
                found[key] = float(line.split("=", 1)[1])
            except (IndexError, ValueError):
                return None
    if len(found) != 3:
        return None
    return found["YAVG"], found["YMAX"] - found["YMIN"]

"""Enumerating a source root with ``stat`` only — never an ``open``.

One walk produces everything the rest of the pipeline needs: the file list, a
cheap structural sample for plugin detection, and a signature that is stable
across runs and changes when a file is added, removed, resized or touched.

A title may physically live on another volume, reached through a directory
junction (``streaming-community``'s second content root does exactly that). Such
a title is walked, and its files carry their *real* path, so the clone link
names the volume that holds the bytes. Two guards make that safe:

* a link is followed only at depth one (a title folder), and only when its
  target lies outside the source root — an alias inside the tree or a target
  that contains the tree is refused, which is what stops an ancestor junction
  from looping the walk;
* every directory carries its ``(st_dev, st_ino)`` identity and is visited at
  most once, so no link arrangement can make the walk revisit a directory.

A title whose link target cannot be read (a sleeping volume, a permission, a
transient I/O error) is never silently treated as empty: it is reported as
unreadable and the planner keeps every row under it, because "asks and fails"
and "was deleted" must never be guessed in the destructive direction.
"""

from __future__ import annotations

import fnmatch
import hashlib
import logging
import os
import stat as stat_module
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from . import fsutil
from .config import SourceRoot
from .models import VIDEO_EXTENSIONS, DirectorySample, MediaFile, ScanResult, UnreadableTitle
from .plugin_api import DetectContext

logger = logging.getLogger("mediaforge.scan")

SAMPLE_NAMES = 6


class ScanError(RuntimeError):
    """A source root could not be read at all."""


@dataclass(frozen=True, slots=True)
class TitleProbe:
    """What one depth-one directory of a root is, before anything is walked.

    ``error`` is ``None`` only when the title can be enumerated and may be
    walked. Any other value means "keep, do not prune": the target is away, it
    cannot be read, or following it would leave the tree's structure.
    """

    relpath: str
    logical: Path
    target: Path
    error: str | None

    @property
    def walkable(self) -> bool:
        return self.error is None


def _describe(exc: OSError) -> str:
    text = exc.strerror or str(exc)
    winerror = getattr(exc, "winerror", None)
    return f"{text} (winerror {winerror})" if winerror else text


def _lstat_mode(path: Path) -> int | None:
    try:
        return os.lstat(str(path)).st_mode
    except OSError:
        return None


def _looks_like_directory(entry: os.DirEntry[str], path: Path) -> bool:
    """True for a real directory or for a link that may name one.

    A Windows junction reports ``S_IFDIR`` in its own ``lstat`` even when its
    target is away, which is how a broken linked title is still recognised as a
    title instead of being mistaken for a stray file and dropped. A dangling
    symbolic link (the POSIX shape) reports ``S_IFLNK`` instead, because nothing
    can tell it apart from a link to a file: it is offered as a possible title
    too, and the probe then reports it unreadable so its rows are kept.
    """
    if entry.is_dir(follow_symlinks=True):
        return True
    if not fsutil.is_reparse_point(path) and not fsutil.is_symlink(path):
        return False
    if not os.path.exists(str(path)):
        return True
    mode = _lstat_mode(path)
    return mode is not None and stat_module.S_ISDIR(mode)


def _probe_readable(target: Path) -> str | None:
    """``None`` when ``target`` enumerates, else the reason it does not."""
    try:
        with os.scandir(target) as entries:
            next(entries, None)
    except OSError as exc:
        return _describe(exc)
    return None


def _link_destination(path: Path) -> Path | None:
    """Where the link at ``path`` really points, even if the target is away.

    ``os.path.realpath`` resolves a Windows junction and every link on the way
    to its final directory without needing the target to exist; ``readlink`` is
    the fallback for a link whose text ``realpath`` refused. The result is the
    path a clone entry has to name: the volume that holds the bytes, not the
    junction's own name on the source volume.
    """
    try:
        resolved = Path(os.path.realpath(str(path)))
    except OSError:
        resolved = None
    if resolved is not None and fsutil.normalise(resolved) != fsutil.normalise(path):
        return resolved
    target = fsutil.link_target(path)
    if target is None or fsutil.normalise(target) == fsutil.normalise(path):
        return None
    return target


def _title_probe(logical: Path, root_path: Path, relpath: str) -> TitleProbe | None:
    """Classify one entry of the root that looks like a directory, or None.

    A Windows junction keeps ``S_IFDIR`` in its own ``lstat`` even when its
    target volume is away, which is how a *linked* title is told from a symlink
    that merely names a file. A POSIX symlink whose target is gone cannot be
    told apart from a link to a file, so it is kept rather than dropped: the
    only wrong answer here is the destructive one.
    """
    if fsutil.is_reparse_point(logical):
        mode = _lstat_mode(logical)
        names_a_directory = (mode is not None and stat_module.S_ISDIR(mode)) or fsutil.is_dir(
            logical
        )
        if not names_a_directory and os.path.exists(str(logical)):
            return None  # a link to a file, not a title folder
        target = _link_destination(logical)
        if target is None:
            return TitleProbe(relpath, logical, logical, "the directory link names no target")
        if fsutil.is_within(target, root_path):
            return TitleProbe(
                relpath, logical, target, f"its link target {target} is inside the source root"
            )
        if fsutil.is_within(root_path, target):
            return TitleProbe(
                relpath, logical, target, f"its link target {target} contains the source root"
            )
    else:
        if fsutil.is_dir(logical):
            target = logical
        elif fsutil.is_symlink(logical):
            target = _link_destination(logical) or logical
            return TitleProbe(relpath, logical, target, "its link target cannot be read")
        else:
            return None
    error = _probe_readable(target)
    return TitleProbe(relpath, logical, target, error)


def probe_title_dirs(
    root_path: Path, exclude_globs: tuple[str, ...] = ()
) -> tuple[TitleProbe, ...]:
    """Every depth-one title folder of ``root_path``, classified but not walked.

    The liveness sweep asks the same question on its own clock: a per-row "does
    this file exist" answers no for every file of a title whose volume is
    asleep, exactly as it does for a deleted file.
    """
    try:
        with os.scandir(root_path) as entries:
            names = sorted(entry.name for entry in entries)
    except OSError:
        return ()
    probes: list[TitleProbe] = []
    for name in names:
        if name.startswith("."):
            continue
        logical = root_path / name
        rel = str(PureWindowsPath(name))
        if any(
            fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(rel, pattern)
            for pattern in exclude_globs
        ):
            continue
        probe = _title_probe(logical, root_path, rel)
        if probe is not None:
            probes.append(probe)
    return tuple(probes)


class _Walk:
    """The explicit walk: identity-guarded, link-aware, one pass per root."""

    def __init__(self, root: Path, skip, root_id: str) -> None:
        self.root = root
        self.root_id = root_id
        self._skip = skip
        self.files: list[MediaFile] = []
        self.dirs: list[DirectorySample] = []
        self.skipped: list[str] = []
        self.unreadable: list[UnreadableTitle] = []
        self._visited: dict[tuple[int, int], str] = {}

    def run(self) -> None:
        identity = self._identity(self.root)
        if identity is not None:
            self._visited[identity] = "."
        self._read(self.root, self.root, depth=0)

    def _identity(self, path: Path) -> tuple[int, int] | None:
        try:
            return fsutil.inode_of(path)
        except OSError:
            return None

    def _keep_unreadable(self, probe: TitleProbe) -> None:
        assert probe.error is not None
        self.unreadable.append(
            UnreadableTitle(relpath=probe.relpath, real_path=probe.target, error=probe.error)
        )
        self.skipped.append(f"{probe.relpath} (cannot be read: {probe.error})")
        logger.warning(
            "%s: cannot be read at %s (%s); keeping every tracked entry under it",
            probe.relpath,
            probe.target,
            probe.error,
        )

    def _read(self, logical: Path, real: Path, *, depth: int) -> None:
        try:
            with os.scandir(logical) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError as exc:
            if depth == 0:
                raise ScanError(f"Source root cannot be read: {logical}: {_describe(exc)}") from exc
            if depth == 1:
                probe = TitleProbe(
                    str(fsutil.relpath(self.root, logical)), logical, real, _describe(exc)
                )
                self._keep_unreadable(probe)
            else:
                self.skipped.append(
                    f"{fsutil.relpath(self.root, logical)} (cannot be read: {_describe(exc)})"
                )
            return

        videos = 0
        sidecars: list[str] = []
        samples: list[str] = []

        for entry in entries:
            name = entry.name
            full = logical / name
            rel = fsutil.relpath(self.root, full)
            if name.startswith("."):
                self.skipped.append(str(rel))
                continue
            directory = _looks_like_directory(entry, full)
            if directory and self._skip(name, str(rel)):
                self.skipped.append(str(rel))
                continue
            if directory:
                if depth == 0:
                    self._title(full, depth + 1)
                elif fsutil.is_reparse_point(full):
                    # Inside a title a link is still not followed: only the
                    # title itself is allowed to cross a volume.
                    self.skipped.append(f"{rel} (reparse point)")
                else:
                    self._plain_dir(full, real / name, depth + 1)
                continue

            if full.suffix.lower() not in VIDEO_EXTENSIONS:
                sidecars.append(name)
                continue
            try:
                info = entry.stat()
            except OSError:
                self.skipped.append(f"{rel} (vanished)")
                continue
            self.files.append(
                MediaFile(
                    path=real / name,
                    relpath=rel,
                    size=info.st_size,
                    mtime_ns=info.st_mtime_ns,
                    dev=info.st_dev,
                    ino=info.st_ino,
                    root_id=self.root_id,
                )
            )
            videos += 1
            if len(samples) < SAMPLE_NAMES:
                samples.append(name)

        if depth == 1:
            self.dirs.append(
                DirectorySample(
                    name=logical.name,
                    relpath=fsutil.relpath(self.root, logical),
                    video_count=videos,
                    sidecar_names=tuple(sidecars),
                    sample_names=tuple(samples),
                )
            )

    def _title(self, logical: Path, depth: int) -> None:
        rel = str(fsutil.relpath(self.root, logical))
        probe = _title_probe(logical, self.root, rel)
        if probe is None:
            return  # a link to a file: it is not a title and has no files to plan
        if not probe.walkable:
            self._keep_unreadable(probe)
            return
        identity = self._identity(probe.target)
        if identity is None:
            self._keep_unreadable(
                TitleProbe(rel, logical, probe.target, "its target vanished while being probed")
            )
            return
        previous = self._visited.get(identity)
        if previous is not None:
            self._keep_unreadable(
                TitleProbe(
                    rel,
                    logical,
                    probe.target,
                    f"its target was already visited as {previous}",
                )
            )
            return
        self._visited[identity] = rel
        self._read(logical, probe.target, depth=depth)

    def _plain_dir(self, logical: Path, real: Path, depth: int) -> None:
        identity = self._identity(logical)
        if identity is None:
            self.skipped.append(f"{fsutil.relpath(self.root, logical)} (vanished)")
            return
        previous = self._visited.get(identity)
        if previous is not None:
            self.skipped.append(
                f"{fsutil.relpath(self.root, logical)} (already visited as {previous})"
            )
            return
        self._visited[identity] = str(fsutil.relpath(self.root, logical))
        self._read(logical, real, depth=depth)


class Scanner:
    def __init__(self, exclude_globs: tuple[str, ...] = ()) -> None:
        self._globs = tuple(exclude_globs)

    def _skip(self, name: str, relpath: str) -> bool:
        if name.startswith("."):
            return True
        return any(
            fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(relpath, pattern)
            for pattern in self._globs
        )

    def enumerate_root(self, root: SourceRoot) -> ScanResult:
        root_path = root.path
        if not root_path.is_dir():
            raise ScanError(f"Source '{root.root_id}' is not a directory: {root_path}")

        walk = _Walk(root_path, self._skip, root.root_id)
        walk.run()

        files = tuple(walk.files)
        return ScanResult(
            root_id=root.root_id,
            root_path=root_path,
            files=files,
            dirs=tuple(walk.dirs),
            signature=signature_of(files),
            skipped=tuple(walk.skipped),
            unreadable=tuple(walk.unreadable),
        )

    def detect_context(self, scan: ScanResult) -> DetectContext:
        histogram: dict[str, int] = {}
        for media in scan.files:
            key = media.path.suffix.lower()
            histogram[key] = histogram.get(key, 0) + 1
        return DetectContext(
            root_id=scan.root_id,
            root_path=scan.root_path,
            dirs=scan.dirs,
            total_files=len(scan.files),
            extension_histogram=histogram,
        )


def signature_of(files: tuple[MediaFile, ...]) -> str:
    """sha256 over ``relpath|size|mtime_ns`` sorted — cheap and order-independent."""
    digest = hashlib.sha256()
    for line in sorted(f"{f.relpath.as_posix()}|{f.size}|{f.mtime_ns}" for f in files):
        digest.update(line.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()

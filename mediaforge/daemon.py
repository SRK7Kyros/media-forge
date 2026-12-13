"""The daemon: decides *when* to run the CLI verbs, and nothing else.

The rule this file exists to enforce:

    the core never runs as a daemon. The daemon owns no state and writes
    nothing - it only decides *when* to run commands you could type yourself.

So it opens no database, takes no lock and imports no reconciler. Every action
is a subprocess (``mediaforge sync``, ``mediaforge sync --full``,
``mediaforge sweep``): a plugin that dies kills one child instead of the
supervisor, and every line in the log names a command you can run by hand.

Three layers decide *when*, and the order matters:

1. events arm a root (:mod:`mediaforge.events`) - a hint, never a truth;
2. the stat signature of a **polled** root arms it
   (:class:`mediaforge.watcher.PollingWatcher`), which is the only signal an
   SMB/NFS share can give;
3. a periodic full pass and an idle sweep run anyway, because both inputs can be
   silent: an overflow, an event the OS never delivered, a share that emits
   nothing at all.

A fourth input answers the one question a restart cannot avoid: what moved while
the daemon was down. The first tick compares each root's stored signature with one
walk taken now (``mediaforge drift``, in a child, so this process still opens no
database) and syncs only the roots that disagree - a restart used to be a full
pass by design, which asked Jellyfin to rescan the whole library at boot whether
anything had changed or not.

A delete event schedules the sweep one grace window later instead of reacting to
it, which is what keeps a downloader's delete-and-recreate from flapping the
mirror - the decision the old one-second liveness loop made ten times a minute.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .config import Settings
from .drift import CHANGED, UNCHANGED
from .events import Event, EventKind, EventSource, make_event_source
from .exitcodes import EXIT_CONFIG, EXIT_LOCKED, EXIT_OK
from .scan import ScanError, Scanner
from .watcher import PollingWatcher

#: Longest the loop sleeps with nothing to do, so a clock jump or a missed wake-up
#: still gets a tick.
IDLE_WAIT_S = 60.0

#: First retry after the full pass failed; doubles to the maximum while it keeps
#: failing. A per-root failure needs none: the watcher re-arms that root.
RETRY_MIN_S = 30.0
RETRY_MAX_S = 600.0

FOREVER = float("inf")

#: How many distinct title folders one root's hint list keeps before it stops
#: naming them. A burst deep enough to overflow the event queue is answered by a
#: full pass anyway, so the cap only stops a pathological root from growing the
#: daemon's memory one title at a time.
MAX_HINT_TITLES = 64

#: How many of them the log line names before it says how many more there were.
HINT_NAMES_IN_LOG = 6

#: How often a supervised daemon asks whether its supervisor still exists.
SUPERVISOR_CHECK_S = 5.0

#: Children run below normal priority on Windows. A reconcile pass competes with
#: Jellyfin's own scan, Defender and whatever the user is doing, and the disk
#: queue at boot is what made a full pass feel broken.
CHILD_CREATIONFLAGS = (
    getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0) if os.name == "nt" else 0
)

SYNCHRONIZE = 0x00100000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
WAIT_TIMEOUT = 0x102


def pid_alive(pid: int) -> bool:
    """True when ``pid`` names a process that has not exited.

    ``os.kill(pid, 0)`` is the POSIX way to ask, and on Windows it is not: there
    the signal argument becomes ``TerminateProcess``'s exit code, so asking would
    kill the process it asked about. Windows answers through a waitable handle.
    """
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    kernel32.WaitForSingleObject.restype = ctypes.c_ulong
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    for access in (SYNCHRONIZE, PROCESS_QUERY_LIMITED_INFORMATION):
        handle = kernel32.OpenProcess(access, False, pid)
        if not handle:
            continue
        try:
            if access == SYNCHRONIZE:
                return kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
            return True
        finally:
            kernel32.CloseHandle(handle)
    return False


class SupervisorWatch:
    """Stops the daemon when the process that supervises it has gone.

    A daemon outlives its supervisor: it is a child of it, but Windows does not
    take a child down with its parent. That orphan keeps holding the state
    directory's :class:`InstanceGuard`, so the next supervisor can never start a
    daemon of its own - measured 2026-12-10: killing the supervisor's pwsh left
    the daemon running and every restart attempt answered exit 4 for as long as
    the orphan lived, which is a mirror nobody would restart if *it* died.

    So a daemon that was started by the supervisor (``MF_SUPERVISOR_PID``, which
    only the supervisor exports) exits when that pid is gone. A daemon started by
    hand has no such pid and is left alone.
    """

    def __init__(
        self,
        pid: int,
        *,
        on_gone,
        period: float = SUPERVISOR_CHECK_S,
        logger: logging.Logger | None = None,
    ) -> None:
        self.pid = pid
        self.on_gone = on_gone
        self.period = period
        self.logger = logger
        self._halt = threading.Event()
        self._thread: threading.Thread | None = None

    @classmethod
    def from_settings(
        cls, settings: Settings, *, on_gone, logger: logging.Logger | None = None
    ) -> SupervisorWatch | None:
        if settings.supervisor_pid <= 0:
            return None
        return cls(settings.supervisor_pid, on_gone=on_gone, logger=logger)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="mf-supervisor-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._halt.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _loop(self) -> None:
        while True:
            if not pid_alive(self.pid):
                if self.logger is not None:
                    self.logger.warning(
                        "supervisor PID %d is gone; stopping so the next supervisor can take over",
                        self.pid,
                    )
                self.on_gone()
                return
            if self._halt.wait(self.period):
                return


class InstanceGuard:
    """One daemon per state directory, enforced by the OS.

    The daemon deliberately holds no *database* lock: that belongs to the writers
    and is what makes ``sync`` refuse a second writer with exit code 4. Nothing in
    that lock, however, stops two *daemons* from running over the same state
    directory - and two daemons are not redundancy: each would spawn its own
    sync/sweep children, each child would find the other's lock, and the mirror
    would alternate between "ran" and "somebody else is writing" forever.

    So the daemon takes a mutex named after the state directory it would write
    journals into. ``Global\\`` on purpose: a daemon started by the service (in a
    task session) and one started by hand (an interactive session) must exclude
    each other, and a Local-namespace mutex is per-session. Measured on this host
    2026-12-10: an unelevated process can create and acquire a Global one, the
    same way ``supervisor.ps1`` in the opencode-remote config directory does.

    A state directory of its own (a scratch run, a test) gets a name of its own,
    which is the point: two checkouts are two worlds, one state directory is one.
    """

    def __init__(self, name: str, *, logger: logging.Logger | None = None) -> None:
        self.name = name
        self.logger = logger
        self._handle: Any = None
        self._kernel32: Any = None
        self._fd: int | None = None

    @classmethod
    def for_state_dir(
        cls, state_dir: Path, *, logger: logging.Logger | None = None
    ) -> InstanceGuard:
        digest = hashlib.sha1(  # noqa: S324 - a name, not a signature
            str(state_dir).casefold().encode("utf-8")
        ).hexdigest()[:16]
        return cls(f"Global\\MediaForgeDaemon-{digest}", logger=logger)

    def acquire(self) -> bool:
        """Take the guard. False means a daemon already holds it."""
        if os.name == "nt":
            return self._acquire_windows()
        return self._acquire_posix()

    def _kernel(self):
        """kernel32 with the two prototypes spelled out.

        Without ``argtypes`` ctypes truncates a 64-bit HANDLE to ``int`` on the way
        into ``CloseHandle``, which silently leaks the mutex instead of releasing
        it - and a leaked mutex makes every later daemon exit as a duplicate.
        """
        library = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        library.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        library.CreateMutexW.restype = ctypes.c_void_p
        library.CloseHandle.argtypes = [ctypes.c_void_p]
        library.CloseHandle.restype = ctypes.c_int
        return library

    def _acquire_windows(self) -> bool:
        kernel32 = self._kernel()
        handle = kernel32.CreateMutexW(None, False, self.name)
        if not handle:
            # A permission problem must not stop the daemon from running: the
            # guard is a safety net, and a daemon that refuses to start because
            # it cannot create a name is worse than a duplicate one.
            if self.logger is not None:
                self.logger.warning(
                    "cannot create the single-instance mutex %s (error %d); running without it",
                    self.name,
                    ctypes.get_last_error(),
                )
            return True
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        self._handle = handle
        self._kernel32 = kernel32
        return True

    def _acquire_posix(self) -> bool:
        import fcntl

        path = Path(self.name.removeprefix("Global\\").replace("\\", "-"))
        fd = os.open(  # noqa: PTH123 - an exclusive lock needs a raw descriptor
            str(Path(os.environ.get("TMPDIR", "/tmp")) / path), os.O_CREAT | os.O_RDWR, 0o600
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def release(self) -> None:
        if self._handle is not None:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None
        if self._fd is not None:
            import fcntl

            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None


class Runner(Protocol):
    """Runs one verb and returns its exit code."""

    def __call__(self, argv: tuple[str, ...]) -> int: ...


def command(
    settings: Settings, argv: tuple[str, ...], extra_args: tuple[str, ...] = ()
) -> list[str]:
    """The argv of a child: the same interpreter, checkout and ``.env`` as here."""
    return [
        sys.executable,
        "-m",
        "mediaforge",
        *argv,
        "--root",
        str(settings.repo_root),
        *extra_args,
    ]


class SubprocessRunner:
    """Runs the verb against the same checkout and ``.env`` as the daemon."""

    def __init__(
        self,
        settings: Settings,
        *,
        extra_args: tuple[str, ...] = (),
        logger: logging.Logger | None = None,
    ) -> None:
        self.settings = settings
        self.extra_args = extra_args
        self.logger = logger

    def __call__(self, argv: tuple[str, ...]) -> int:
        cmd = command(self.settings, argv, self.extra_args)
        if argv[0] == "sync":
            # `status` prints the trigger of the last run, so a run started here
            # must not be recorded as "manual" - "who did this" is the first
            # question asked of a journal.
            cmd += ["--trigger", "daemon"]
        if self.logger is not None:
            self.logger.info("$ %s", " ".join(cmd[1:]))
        try:
            done = subprocess.run(  # noqa: S603 - argv, never a shell
                cmd,
                cwd=str(self.settings.repo_root),
                check=False,
                stdout=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CHILD_CREATIONFLAGS,
            )
        except OSError as exc:
            if self.logger is not None:
                self.logger.error("could not start %s: %s", argv[0], exc)
            return 1
        self._report(argv[0], done.stdout)
        return done.returncode

    def _report(self, verb: str, output: str | None) -> None:
        """Put the child's own report in the daemon's log.

        The child's summary lines are the ones a human wants - ``shows ... 12 ops
        applied``, ``art: 4856 item(s)`` - and it prints them unindented; the
        per-operation detail is indented, so it stays at DEBUG where a long pass
        cannot bury the day. The child's stderr is deliberately left alone: it is
        its logging handler writing the same lines the file already holds.
        """
        if self.logger is None or not output:
            return
        for line in output.splitlines():
            text = line.rstrip()
            if not text:
                continue
            if text[:1].isspace():
                self.logger.debug("%s | %s", verb, text.strip())
            else:
                self.logger.info("%s | %s", verb, text)


class SignatureProbe(Protocol):
    """Answers which roots changed since the database last recorded them."""

    def __call__(self) -> dict[str, str] | None: ...


class SubprocessSignatureProbe:
    """Asks a child - ``mediaforge drift`` - rather than opening the database here.

    The daemon holds no state on purpose: it opens no database, takes no lock and
    imports no reconciler, so that every log line names a command you can run by
    hand. The comparison is exactly that command.

    ``None`` means the question could not be answered (a child that failed, output
    that is not the expected shape). The caller must then do what the daemon
    always did at startup - a full pass - because "no answer" is not "unchanged".
    """

    def __init__(self, settings: Settings, *, logger: logging.Logger | None = None) -> None:
        self.settings = settings
        self.logger = logger

    def __call__(self) -> dict[str, str] | None:
        cmd = command(self.settings, ("drift", "--json"))
        if self.logger is not None:
            self.logger.debug("$ %s", " ".join(cmd[1:]))
        try:
            done = subprocess.run(  # noqa: S603 - argv, never a shell
                cmd,
                cwd=str(self.settings.repo_root),
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CHILD_CREATIONFLAGS,
            )
        except OSError as exc:
            if self.logger is not None:
                self.logger.error("could not start drift: %s", exc)
            return None
        if self.logger is not None and done.stderr:
            for line in done.stderr.splitlines():
                if line.strip():
                    self.logger.debug("drift | %s", line.strip())
        if done.returncode != EXIT_OK:
            if self.logger is not None:
                self.logger.error("drift exited %d", done.returncode)
            return None
        try:
            payload = json.loads(done.stdout)
            roots = {str(root_id): str(state) for root_id, state in payload["roots"].items()}
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            if self.logger is not None:
                self.logger.error("drift printed no usable answer: %s", exc)
            return None
        if self.logger is not None:
            for root_id, reason in (payload.get("reasons") or {}).items():
                self.logger.debug("drift | %s: %s", root_id, reason)
        return roots


@dataclass(slots=True)
class DaemonStats:
    syncs: int = 0
    full_passes: int = 0
    sweeps: int = 0
    failures: int = 0


class Daemon:
    """The loop. It writes nothing; it only decides which verb runs when."""

    def __init__(
        self,
        settings: Settings,
        *,
        runner: Runner,
        logger: logging.Logger,
        stop: threading.Event | None = None,
        event_source: EventSource | None = None,
        watcher: PollingWatcher | None = None,
        signature_probe: SignatureProbe | None = None,
        sleeper=None,
        clock=time.monotonic,
    ) -> None:
        self.settings = settings
        self.runner = runner
        self.logger = logger
        self.stop = stop or threading.Event()
        self.clock = clock
        self.signature_probe = signature_probe or SubprocessSignatureProbe(
            settings, logger=logger
        )
        self.sleeper = sleeper or self.stop.wait
        self.sources = {source.root_id: source for source in settings.sources}
        self.root_ids = tuple(self.sources)
        self.source = event_source or make_event_source(
            {root_id: source.path for root_id, source in self.sources.items()},
            mode=settings.watch_mode,
            logger=logger,
            sleeper=self.stop,
        )
        self.gate = watcher or PollingWatcher(
            self.root_ids,
            settle_s=settings.settle_s,
            min_gap_s=settings.min_gap_s,
            startup_grace_s=settings.startup_grace_s,
            monotonic=clock,
        )
        self.scanner = Scanner(settings.exclude_globs)
        self.stats = DaemonStats()
        self.next_poll = 0.0
        self.next_sweep = 0.0
        self.sweep_at: float | None = None
        self._started = False
        #: The first tick asks what changed while we were down instead of running
        #: a full pass blind. ``full_wanted`` is the fallback, not the default.
        self.next_full = self._now() + self._full_interval()
        self.full_wanted = False
        self.full_not_before = 0.0
        self.full_backoff = 0.0
        self._failed_scans: set[str] = set()
        #: root id -> (consecutive failures, when the next attempt is allowed).
        #: A root that cannot be planned (a plugin that refuses the shape) would
        #: otherwise be retried on the settle clock forever, spawning a child and
        #: walking the whole tree each time.
        self._retry: dict[str, tuple[int, float]] = {}
        #: root id -> {title folder: hints}, in arrival order. This is the only
        #: thing the daemon knows about *what* changed: an event names a path, the
        #: path names a title, and the log says which title a run is for. The truth
        #: is still the child's scan - a hint never authors an operation.
        self._hints: dict[str, dict[str, int]] = {}

    # ── loop ────────────────────────────────────────────────────────────────

    def run(self) -> int:
        if self.settings.watch_mode == "off":
            self.logger.error("MF_WATCH_MODE=off: no daemon is started")
            return EXIT_CONFIG
        guard = InstanceGuard.for_state_dir(self.settings.state_dir, logger=self.logger)
        if not guard.acquire():
            self.logger.error(
                "another daemon already holds %s; refusing to run a second one over it",
                self.settings.state_dir,
            )
            return EXIT_LOCKED
        watch = SupervisorWatch.from_settings(
            self.settings, on_gone=self.stop.set, logger=self.logger
        )
        if watch is not None:
            watch.start()
        self.gate.start()
        self.source.start()
        self._announce()
        try:
            while not self.stop.is_set():
                self.tick()
                if self.stop.is_set():
                    break
                self.absorb(self.source.wait(self.wait_timeout()))
        except KeyboardInterrupt:
            self.logger.info("interrupted")
        finally:
            self.source.stop()
            if watch is not None:
                watch.stop()
            guard.release()
            self.logger.info(
                "daemon stopped (%d sync, %d full, %d sweep, %d failed)",
                self.stats.syncs,
                self.stats.full_passes,
                self.stats.sweeps,
                self.stats.failures,
            )
        return EXIT_OK

    def tick(self) -> None:
        """Do whatever is due, in priority order: startup check, full pass, sync, sweep."""
        if not self._started:
            self._startup_delay()
            if self.stop.is_set():
                return
            self._startup_reconcile()
            self._started = True
        now = self._now()
        if (self.full_wanted or now >= self.next_full) and now >= self.full_not_before:
            self.full_wanted = False
            self.next_full = now + self._full_interval()
            self._run_full()
            return
        self._rearm_due(now)
        ready = self.gate.poll(self._signatures(now))
        if ready:
            self._run_sync(ready)
        if self._sweep_due(now):
            # An event-scheduled sweep fires *after* the window, so the child
            # must not wait it again. The idle sweep has no earlier observation
            # to compare against, so it applies the window itself - observing
            # twice, one grace apart, is the whole point of the window.
            scheduled = self.sweep_at is not None and now >= self.sweep_at
            self._run_sweep(windowed=not scheduled)

    def absorb(self, events: tuple[Event, ...]) -> None:
        for event in events:
            if event.kind is EventKind.OVERFLOW:
                self.logger.warning(
                    "%s: the event queue overflowed, so nothing in it can be trusted; "
                    "scheduling a full pass and a sweep",
                    event.root_id,
                )
                self.full_wanted = True
                self.full_not_before = self._now()
                # One window, like a delete: a burst of them is the worst moment
                # to prune on, because half the files may be mid-replace.
                self._schedule_sweep(self._now() + self.settings.liveness_grace_s)
                return
            # A root that is backing off sits on its own clock: an event storm
            # must not pull a failing run forward every few seconds.
            if event.root_id not in self._retry:
                self.gate.arm(event.root_id)
            self._note_hint(event)
            if event.kind in (EventKind.DELETED, EventKind.MOVED):
                self._schedule_sweep(self._now() + self.settings.liveness_grace_s)

    def _note_hint(self, event: Event) -> None:
        """Remember which title folder an event named, so the log can say it."""
        title = self._title_of(event)
        if title is None:
            return
        hints = self._hints.get(event.root_id)
        if hints is None:
            hints = self._hints[event.root_id] = {}
        if title in hints:
            hints[title] += 1
        elif len(hints) < MAX_HINT_TITLES:
            hints[title] = 1
        else:
            hints["(+ more)"] = hints.get("(+ more)", 0) + 1

    def _title_of(self, event: Event) -> str | None:
        """The first path component under the event's root: a title folder.

        Events arrive for files deep inside a title (``.../Title (2024)/Title
        (2024) - E01 1080p.mkv``), so the first component is the unit a
        regeneration is *about*. A path that is not under its root names nothing.
        """
        source = self.sources.get(event.root_id)
        if source is None or not event.path:
            return None
        root = str(source.path).rstrip("\\/")
        path = str(event.path)
        head = path[: len(root)]
        if head.casefold() != root.casefold():
            return None
        rest = path[len(root) :].strip("\\/")
        if not rest:
            return None
        return rest.split("\\")[0].split("/")[0] or None

    def wait_timeout(self) -> float:
        """How long the event source may block before a timer needs the loop."""
        now = self._now()
        candidates = [IDLE_WAIT_S]
        due = self.gate.next_due(now)
        if due is not None:
            candidates.append(due - now)
        if self.source.polled and self.settings.poll_interval_s > 0:
            candidates.append(self.next_poll - now)
        if self.sweep_at is not None:
            candidates.append(self.sweep_at - now)
        if self.settings.liveness_interval_s > 0:
            candidates.append(self.next_sweep - now)
        if self.full_wanted:
            candidates.append(self.full_not_before - now)
        for _failures, not_before in self._retry.values():
            if not_before != FOREVER:
                candidates.append(not_before - now)
        return max(0.0, min(candidates))

    # ── the three verbs ─────────────────────────────────────────────────────

    def _run_sync(self, ready: list[str]) -> None:
        # One child per root: a shared exit code would make one unreconcilable
        # root look like a failure of every root in the batch, and would back off
        # the healthy ones with it.
        for root_id in ready:
            self.stats.syncs += 1
            self._log_hints(root_id)
            if self._run(("sync", "--source", root_id)) == EXIT_OK:
                self.gate.mark_ran(root_id)
                self._retry.pop(root_id, None)
                continue
            # Never claim a run that did not happen, and never retry it on the
            # settle clock: a root that keeps failing is a defect to read.
            failures = self._retry.get(root_id, (0, 0.0))[0] + 1
            delay = min(RETRY_MIN_S * (2 ** (failures - 1)), RETRY_MAX_S)
            self._retry[root_id] = (failures, self._now() + delay)
            self.logger.info(
                "%s: next attempt in %.0fs (%d failed run(s))", root_id, delay, failures
            )

    def _log_hints(self, root_id: str) -> None:
        """Say which titles a run is for, then forget them.

        This is the line that answers "what did the daemon touch and why": the
        *what* is the child's own report (logged right after), and the *why* is
        these title folders, in the order their first event arrived.
        """
        hints = self._hints.pop(root_id, None)
        if not hints:
            self.logger.info("%s: settled with no title hint (a poll or a safety net)", root_id)
            return
        total = sum(hints.values())
        named = [title for title in hints if not title.startswith("(")]
        shown = ", ".join(repr(title) for title in named[:HINT_NAMES_IN_LOG])
        rest = len(named) - len(named[:HINT_NAMES_IN_LOG])
        more = f" (+{rest} more title(s))" if rest > 0 else ""
        self.logger.info(
            "%s: %d event(s) under %d title(s): %s%s",
            root_id,
            total,
            len(named),
            shown or "-",
            more,
        )

    def _rearm_due(self, now: float) -> None:
        """Re-arm a root whose backoff has expired, once."""
        for root_id, (failures, not_before) in list(self._retry.items()):
            if now >= not_before:
                self.gate.arm(root_id)
                self._retry[root_id] = (failures, FOREVER)

    def _startup_delay(self) -> None:
        """Spend the boot window once, before anything is walked or spawned.

        A boot is the worst moment to add I/O: Jellyfin is starting its own scan,
        Defender is scanning what the downloader just wrote and Windows is still
        loading drivers. Nothing here is urgent to the second, and
        ``MF_STARTUP_DELAY_SECONDS=0`` turns it off.
        """
        delay = self.settings.startup_delay_s
        if delay <= 0:
            return
        self.logger.info(
            "startup: first tick in %.0fs (MF_STARTUP_DELAY_SECONDS)", delay
        )
        self.sleeper(delay)

    def _startup_reconcile(self) -> None:
        """Compare each root with its recorded signature instead of syncing blind.

        Unchanged: no child at all. Changed: that root alone, through the ordinary
        settle gate, because a file may still be being written. No answer (no
        database, an unreadable root, a probe that failed): the full pass this
        used to run unconditionally - the fallback has to be the old behaviour,
        never a silent "nothing happened".
        """
        observed = self.signature_probe()
        if observed is None:
            self._want_full("the recorded signatures could not be read")
            return
        unanswered = [
            root_id
            for root_id in self.root_ids
            if observed.get(root_id) not in (CHANGED, UNCHANGED)
        ]
        if unanswered:
            self._want_full(f"no recorded signature for {', '.join(unanswered)}")
            return
        changed = [root_id for root_id in self.root_ids if observed[root_id] == CHANGED]
        if not changed:
            self.logger.info(
                "startup: %d root(s) match their recorded signature; nothing to run",
                len(self.root_ids),
            )
            return
        for root_id in changed:
            self.gate.note_change(root_id)
        self.logger.info(
            "startup: %s changed since the recorded scan; syncing %s once settled",
            ", ".join(changed),
            "it" if len(changed) == 1 else "them",
        )

    def _want_full(self, reason: str) -> None:
        self.logger.warning(
            "startup: %s; running a full pass, as before", reason
        )
        self.full_wanted = True
        self.full_not_before = 0.0

    def _run_full(self) -> None:
        self.stats.full_passes += 1
        if self._run(("sync", "--full")) == EXIT_OK:
            self.full_backoff = 0.0
            # The pass covered every root, so no root needs a second sync just
            # because its signature moved while the pass was running, and no hint
            # is left owed.
            self._hints.clear()
            now = self._now()
            for root_id in self.root_ids:
                self.gate.mark_ran(root_id, now)
            return
        delay = RETRY_MIN_S if self.full_backoff <= 0 else min(self.full_backoff * 2, RETRY_MAX_S)
        self.full_backoff = delay
        self.full_wanted = True
        self.full_not_before = self._now() + delay

    def _run_sweep(self, *, windowed: bool) -> None:
        self.stats.sweeps += 1
        if not windowed:
            self.sweep_at = None
        # An idle sweep must not swallow a scheduled one: the delete that asked
        # for it is still waiting, and a sweep that fires before its window is
        # exactly what the window exists to prevent.
        self.next_sweep = self._now() + self.settings.liveness_interval_s
        # A scheduled sweep has already waited the window; an idle one asks the
        # child for the configured window, and the child waits it only when there
        # is something to wait for. `--tree-due` keeps the clone-tree walk on its
        # own schedule: without it every one of these 30 s children walked all
        # 16 000 entries of the clone, which is what kept a 5400-rpm disk busy.
        argv = (
            ("sweep", "--tree-due")
            if windowed
            else ("sweep", "--grace", "0", "--tree-due")
        )
        self._run(argv)

    def _run(self, argv: tuple[str, ...]) -> int:
        code = self.runner(argv)
        verb = " ".join(argv)
        if code == EXIT_OK:
            return code
        if code == EXIT_LOCKED:
            # Another instance is mid-run: normal, not a defect in this one. It is
            # also not a completed run, so the caller still re-arms or backs off.
            self.logger.info("%s: another mediaforge holds the lock; will retry", verb)
            return code
        self.stats.failures += 1
        self.logger.error("%s: exited %d", verb, code)
        return code

    # ── inputs ──────────────────────────────────────────────────────────────

    def _signatures(self, now: float) -> dict[str, str]:
        """One walk per *polled* root on the polling clock; events carry the rest."""
        polled = self.source.polled
        if not polled or self.settings.poll_interval_s <= 0 or now < self.next_poll:
            return {}
        self.next_poll = now + self.settings.poll_interval_s
        signatures: dict[str, str] = {}
        for root_id in sorted(polled):
            source = self.sources.get(root_id)
            if source is None:
                continue
            try:
                signatures[root_id] = self.scanner.enumerate_root(source).signature
                self._failed_scans.discard(root_id)
            except ScanError as exc:
                if root_id not in self._failed_scans:
                    self.logger.error("scan failed for %s: %s", root_id, exc)
                    self._failed_scans.add(root_id)
        return signatures

    def _sweep_due(self, now: float) -> bool:
        if self.sweep_at is not None and now >= self.sweep_at:
            return True
        return self.settings.liveness_interval_s > 0 and now >= self.next_sweep

    def _schedule_sweep(self, at: float) -> None:
        self.sweep_at = at if self.sweep_at is None else min(self.sweep_at, at)

    def _full_interval(self) -> float:
        interval = self.settings.full_scan_interval_s
        return interval if interval > 0 else FOREVER

    # ── logging ─────────────────────────────────────────────────────────────

    def _announce(self) -> None:
        self.logger.info(
            "daemon: %d root(s) via %s -> %s (settle %.0fs, poll %.0fs, full %.0fs, "
            "idle sweep %.0fs, min gap %.0fs)",
            len(self.root_ids),
            self.source.name,
            self.settings.clone_root,
            self.settings.settle_s,
            self.settings.poll_interval_s,
            self.settings.full_scan_interval_s,
            self.settings.liveness_interval_s,
            self.settings.min_gap_s,
        )
        for root_id in sorted(self.source.polled):
            self.logger.info(
                "%s: polling every %.0fs (this root emits no events)",
                root_id,
                self.settings.poll_interval_s,
            )

    def _now(self) -> float:
        return float(self.clock())


__all__ = ["Daemon", "DaemonStats", "Runner", "SubprocessRunner"]

"""The daemon decides *when*, never *what*: every action is a CLI verb in a child.

These tests pin the rule that makes the split safe - the supervisor owns no
state, holds no lock, and claims a run only when the child said it happened - and
the three inputs that decide when: a changed signature (a share can give nothing
else), a filesystem event (a hint), and the two safety nets (a full pass, an idle
sweep).

Nothing here starts a real child: the runner is a recorder, so the assertions are
about argv and exit codes, which is exactly the contract between the two halves.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from mediaforge import daemon as daemon_module
from mediaforge.daemon import IDLE_WAIT_S, RETRY_MIN_S, Daemon, SubprocessRunner
from mediaforge.events import Event, EventKind
from mediaforge.exitcodes import EXIT_CONFIG, EXIT_LOCKED, EXIT_OK

from .conftest import Fixture, build_library


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeSource:
    """No OS events: every root is polled, and ``wait`` never produces anything."""

    name = "fake"

    def __init__(self, polled: tuple[str, ...] = ("shows", "anime")) -> None:
        self.polled = frozenset(polled)
        self.watched = frozenset()
        self.started = False
        self.timeout: float | None = None

    def start(self) -> None:
        self.started = True

    def wait(self, timeout_s: float) -> tuple[Event, ...]:
        self.timeout = timeout_s
        return ()

    def stop(self) -> None:
        return None


class FakeScanner:
    """Signatures the test can rewrite between ticks.

    The dict is **shared** with the caller on purpose: a copy would make the test
    mutate a map the daemon never reads, and every "nothing changed" assertion
    would pass for the wrong reason.
    """

    def __init__(self, signatures: dict[str, str]) -> None:
        self.signatures = signatures

    def enumerate_root(self, source) -> SimpleNamespace:  # noqa: ANN001 - duck-typed
        return SimpleNamespace(signature=self.signatures[source.root_id])


class Runner:
    """Records argv and answers with the queued exit codes."""

    def __init__(self, codes: tuple[int, ...] = ()) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.codes = list(codes)

    def __call__(self, argv: tuple[str, ...]) -> int:
        self.calls.append(argv)
        return self.codes.pop(0) if self.codes else EXIT_OK


class Probe:
    """Stands in for ``mediaforge drift``: the answer, or ``None`` for no answer."""

    def __init__(self, answer: dict[str, str] | None = None) -> None:
        self.answer = answer
        self.calls = 0

    def __call__(self) -> dict[str, str] | None:
        self.calls += 1
        return self.answer


def _daemon(
    tmp_path: Path,
    clock: Clock,
    *,
    codes: tuple[int, ...] = (),
    library: Fixture | None = None,
    probe: Probe | None = None,
    sleeper=None,  # noqa: ANN001 - the daemon's injected wait
    **overrides: object,
) -> tuple[Daemon, Runner, dict[str, str]]:
    library = library or build_library(tmp_path)
    options: dict[str, object] = {
        "settle_s": 10.0,
        "min_gap_s": 0.0,
        "poll_interval_s": 15.0,
        "full_scan_interval_s": 21600.0,
        "liveness_interval_s": 30.0,
        "liveness_grace_s": 2.0,
        "startup_grace_s": 0.0,
        "startup_delay_s": 0.0,
    }
    options.update(overrides)
    settings = replace(library.settings, **options)
    signatures = {"shows": "a", "anime": "a"}
    runner = Runner(codes)
    daemon = Daemon(
        settings,
        runner=runner,
        logger=logging.getLogger("mediaforge"),
        event_source=FakeSource(),
        # No answer is the default on purpose: a fresh state directory is the case
        # that must still reconcile everything, and the tests below say so.
        signature_probe=probe or Probe(None),
        sleeper=sleeper,
        clock=clock,
    )
    daemon.scanner = FakeScanner(signatures)
    return daemon, runner, signatures


# ── the loop ────────────────────────────────────────────────────────────────


def test_a_first_tick_that_cannot_answer_runs_the_full_pass_as_before(tmp_path: Path) -> None:
    """No database, an unreadable root, a probe that failed: reconcile everything."""
    daemon, runner, _ = _daemon(tmp_path, Clock())
    daemon.tick()
    assert runner.calls == [("sync", "--full")]


def test_a_restart_against_recorded_signatures_spawns_nothing(tmp_path: Path) -> None:
    """The tree did not move while we were down, so there is nothing to run.

    The old first tick was a full pass by design, which asked Jellyfin to rescan
    the whole library at every boot whether anything had changed or not.
    """
    probe = Probe({"shows": "unchanged", "anime": "unchanged"})
    daemon, runner, _ = _daemon(tmp_path, Clock(), probe=probe, liveness_interval_s=0)
    daemon.tick()
    assert probe.calls == 1
    assert runner.calls == []


def test_the_first_tick_syncs_only_the_root_that_changed(tmp_path: Path) -> None:
    """A change is still settled before it is reconciled: the file may be mid-write."""
    clock = Clock()
    probe = Probe({"shows": "changed", "anime": "unchanged"})
    daemon, runner, _ = _daemon(tmp_path, clock, probe=probe, liveness_interval_s=0)
    daemon.tick()
    assert runner.calls == []
    clock.advance(11)
    daemon.tick()
    assert runner.calls == [("sync", "--source", "shows")]


def test_an_unanswered_root_is_not_read_as_unchanged(tmp_path: Path) -> None:
    """A root the comparison could not answer falls back to the full pass.

    Reading a missing answer as "nothing happened" is the one failure this whole
    change could introduce, so the missing root is named and nothing is skipped.
    """
    probe = Probe({"shows": "unchanged"})
    daemon, runner, _ = _daemon(tmp_path, Clock(), probe=probe)
    daemon.tick()
    assert runner.calls == [("sync", "--full")]


def test_the_startup_delay_is_spent_once_before_anything_is_read(tmp_path: Path) -> None:
    """A boot is the worst moment to add I/O, and the wait comes before the walk."""
    clock = Clock()
    probe = Probe({"shows": "unchanged", "anime": "unchanged"})
    seen: list[tuple[float, int]] = []

    def sleeper(seconds: float) -> None:
        seen.append((seconds, probe.calls))

    daemon, runner, _ = _daemon(
        tmp_path,
        clock,
        startup_delay_s=120.0,
        sleeper=sleeper,
        probe=probe,
        liveness_interval_s=0,
    )
    daemon.tick()
    daemon.tick()
    assert seen == [(120.0, 0)]
    assert runner.calls == []


def test_a_zero_startup_delay_waits_for_nothing(tmp_path: Path) -> None:
    seen: list[float] = []
    daemon, runner, _ = _daemon(
        tmp_path, Clock(), startup_delay_s=0.0, sleeper=seen.append, liveness_interval_s=0
    )
    daemon.tick()
    assert seen == []
    assert runner.calls == [("sync", "--full")]


def test_the_six_hour_full_pass_is_still_armed(tmp_path: Path) -> None:
    clock = Clock()
    probe = Probe({"shows": "unchanged", "anime": "unchanged"})
    daemon, runner, _ = _daemon(tmp_path, clock, probe=probe, liveness_interval_s=0)
    daemon.tick()
    assert runner.calls == []
    clock.advance(21600)
    daemon.tick()
    assert runner.calls == [("sync", "--full")]


def test_an_idle_sweep_runs_on_its_own_clock(tmp_path: Path) -> None:
    clock = Clock()
    daemon, runner, _ = _daemon(tmp_path, clock)
    daemon.tick()  # full pass
    daemon.tick()  # the idle sweep is due at startup
    # No event scheduled this one, so the child applies the window itself; the
    # clone-tree walk is not this child's to run on every tick, so it says so.
    assert runner.calls[-1] == ("sweep", "--tree-due")
    clock.advance(29)
    daemon.tick()
    assert runner.calls.count(("sweep", "--tree-due")) == 1
    clock.advance(2)
    daemon.tick()
    assert runner.calls.count(("sweep", "--tree-due")) == 2


def test_a_changed_signature_syncs_only_that_root(tmp_path: Path) -> None:
    clock = Clock()
    daemon, runner, signatures = _daemon(tmp_path, clock)
    daemon.tick()  # full pass
    daemon.tick()  # idle sweep
    clock.advance(1)
    daemon.tick()  # baseline: a first signature is not a change
    assert not [call for call in runner.calls if call[0] == "sync"][1:]

    signatures["shows"] = "b"
    clock.advance(16)
    daemon.tick()  # the poll sees the change and arms the root
    assert runner.calls[-1] != ("sync", "--source", "shows")
    clock.advance(11)
    daemon.tick()  # settled
    assert runner.calls[-1] == ("sync", "--source", "shows")


def test_an_event_arms_a_root_without_waiting_for_the_poll(tmp_path: Path) -> None:
    clock = Clock()
    daemon, runner, _ = _daemon(tmp_path, clock)
    daemon.tick()
    daemon.tick()
    daemon.absorb((Event(EventKind.CREATED, "shows"),))
    clock.advance(11)
    daemon.tick()
    assert runner.calls[-1] == ("sync", "--source", "shows")


def test_a_delete_waits_the_grace_window_before_sweeping(tmp_path: Path) -> None:
    """A downloader's delete-and-recreate must not flap the mirror."""
    clock = Clock()
    daemon, runner, _ = _daemon(tmp_path, clock, settle_s=60.0)
    daemon.tick()
    daemon.tick()
    runner.calls.clear()

    daemon.absorb((Event(EventKind.DELETED, "shows"),))
    clock.advance(1)
    daemon.tick()
    assert runner.calls == []  # the EVENT is not the pruning decision
    clock.advance(1)
    daemon.tick()
    assert runner.calls == [("sweep", "--grace", "0", "--tree-due")]


def test_an_idle_sweep_does_not_swallow_a_scheduled_one(tmp_path: Path) -> None:
    """The probe's own defect: the idle clock wiped a pending delete window.

    With the idle clock faster than the grace window, an idle sweep runs while a
    delete is still being waited out. If that run consumed ``sweep_at`` the
    delete would be answered by the next idle sweep - before its window - and the
    only trace would be an ordering nobody reads.
    """
    clock = Clock()
    daemon, runner, _ = _daemon(tmp_path, clock, liveness_interval_s=3, liveness_grace_s=5)
    daemon.tick()  # full pass
    daemon.tick()  # the idle sweep is due at startup
    runner.calls.clear()

    daemon.absorb((Event(EventKind.DELETED, "shows"),))  # schedules one at t+5
    clock.advance(3)
    daemon.tick()  # the idle clock, not the window
    assert runner.calls == [("sweep", "--tree-due")]

    clock.advance(2)
    daemon.tick()  # the window has passed, so this one prunes now
    assert runner.calls[-1] == ("sweep", "--grace", "0", "--tree-due")


def test_an_overflow_forces_a_full_pass_and_a_sweep(tmp_path: Path) -> None:
    clock = Clock()
    daemon, runner, _ = _daemon(tmp_path, clock)
    daemon.tick()
    daemon.tick()
    runner.calls.clear()

    daemon.absorb((Event(EventKind.OVERFLOW, "shows"),))
    daemon.tick()
    assert runner.calls == [("sync", "--full")]
    clock.advance(2)  # the sweep waits the window, like a delete
    daemon.tick()
    assert runner.calls[-1] == ("sweep", "--grace", "0", "--tree-due")


def test_a_failing_root_backs_off_instead_of_spinning(tmp_path: Path) -> None:
    """Only a child that exited 0 counts as a run, and a repeat is not free.

    Without the backoff a root that can never be planned (a plugin refusing the
    shape) would spawn a child and walk the whole tree on the settle clock forever.
    """
    clock = Clock()
    daemon, runner, _ = _daemon(tmp_path, clock, codes=(EXIT_OK, 1), liveness_interval_s=0)
    daemon.tick()  # full pass
    daemon.absorb((Event(EventKind.CREATED, "shows"),))
    clock.advance(11)
    daemon.tick()  # settled -> one attempt, one failure
    assert runner.calls[-1] == ("sync", "--source", "shows")
    assert daemon.stats.failures == 1

    clock.advance(RETRY_MIN_S - 1)
    daemon.tick()  # the settle window is not the retry clock any more
    assert len(runner.calls) == 2

    clock.advance(1)
    daemon.tick()  # backoff expired: re-armed, settle window restarts
    assert len(runner.calls) == 2
    clock.advance(11)
    daemon.tick()
    assert len(runner.calls) == 3

    clock.advance(RETRY_MIN_S)
    daemon.tick()  # the second failure doubled the delay to 60 s
    assert len(runner.calls) == 3


def test_an_event_cannot_pull_a_failing_root_forward(tmp_path: Path) -> None:
    """A downloader's event storm must not defeat the backoff it is failing under."""
    clock = Clock()
    daemon, runner, _ = _daemon(tmp_path, clock, codes=(EXIT_OK, 1), liveness_interval_s=0)
    daemon.tick()
    daemon.absorb((Event(EventKind.CREATED, "shows"),))
    clock.advance(11)
    daemon.tick()
    assert len(runner.calls) == 2

    for _ in range(5):
        daemon.absorb((Event(EventKind.CREATED, "shows"),))
        clock.advance(2)
        daemon.tick()
    assert len(runner.calls) == 2  # still inside the 30 s backoff


def test_one_failing_root_does_not_penalise_the_other(tmp_path: Path) -> None:
    """Each root is its own child, so its exit code is attributable."""
    clock = Clock()
    daemon, runner, _ = _daemon(tmp_path, clock, codes=(EXIT_OK, 1, EXIT_OK), liveness_interval_s=0)
    daemon.tick()  # full pass
    daemon.absorb((Event(EventKind.CREATED, "shows"), Event(EventKind.CREATED, "anime")))
    clock.advance(11)
    daemon.tick()
    assert len(runner.calls) == 3  # full pass + one child per root
    assert len(daemon._retry) == 1  # noqa: SLF001 - exactly one root is backing off


def test_a_success_clears_the_backoff(tmp_path: Path) -> None:
    clock = Clock()
    daemon, runner, _ = _daemon(tmp_path, clock, liveness_interval_s=0)
    daemon.tick()  # full pass
    daemon._retry["shows"] = (4, clock.now + 5)  # noqa: SLF001 - a failing history

    clock.advance(6)
    daemon.tick()  # the backoff expired, so the root is armed again
    assert len(runner.calls) == 1

    clock.advance(11)
    daemon.tick()  # settled, and this time the child exits 0
    assert runner.calls[-1] == ("sync", "--source", "shows")
    assert "shows" not in daemon._retry  # noqa: SLF001


def test_a_successful_sync_is_not_repeated(tmp_path: Path) -> None:
    clock = Clock()
    daemon, runner, _ = _daemon(tmp_path, clock, liveness_interval_s=0)
    daemon.tick()
    daemon.absorb((Event(EventKind.CREATED, "shows"),))
    clock.advance(11)
    daemon.tick()
    assert runner.calls[-1] == ("sync", "--source", "shows")

    clock.advance(11)
    daemon.tick()
    assert len(runner.calls) == 2


def test_a_failed_full_pass_backs_off_and_tries_again(tmp_path: Path) -> None:
    clock = Clock()
    daemon, runner, _ = _daemon(tmp_path, clock, codes=(1, 1), liveness_interval_s=0)
    daemon.tick()
    assert runner.calls == [("sync", "--full")]
    assert daemon.stats.full_passes == 1
    assert daemon.stats.failures == 1

    daemon.tick()
    assert runner.calls == [("sync", "--full")]  # not retried on the next tick
    assert daemon.full_wanted is True
    clock.advance(RETRY_MIN_S)
    daemon.tick()
    assert runner.calls == [("sync", "--full"), ("sync", "--full")]
    assert daemon.stats.failures == 2


def test_a_locked_child_is_not_a_failure(tmp_path: Path) -> None:
    """Exit 4 is another instance holding the lock, not a defect in this run."""
    daemon, runner, _ = _daemon(tmp_path, Clock(), codes=(EXIT_LOCKED,), liveness_interval_s=0)
    daemon.tick()
    assert runner.calls == [("sync", "--full")]
    assert daemon.stats.failures == 0
    assert daemon.full_wanted is True


def test_the_daemon_refuses_to_start_with_watching_off(tmp_path: Path) -> None:
    daemon, runner, _ = _daemon(tmp_path, Clock(), watch_mode="off")
    assert daemon.run() == EXIT_CONFIG
    assert runner.calls == []


def test_the_wait_is_bounded(tmp_path: Path) -> None:
    daemon, _runner, _ = _daemon(tmp_path, Clock())
    daemon.tick()
    assert 0.0 <= daemon.wait_timeout() <= IDLE_WAIT_S


def test_an_armed_root_shortens_the_wait_until_it_settles(tmp_path: Path) -> None:
    clock = Clock()
    daemon, _runner, _ = _daemon(tmp_path, clock)
    daemon.tick()  # full pass
    daemon.tick()  # the idle sweep, so its own deadline is in the future
    daemon.absorb((Event(EventKind.CREATED, "shows"),))
    assert daemon.wait_timeout() == pytest.approx(10.0)


# ── the subprocess boundary ──────────────────────────────────────────────────


def test_the_child_runs_the_same_checkout(tmp_path: Path, monkeypatch) -> None:
    library = build_library(tmp_path)
    seen: dict[str, object] = {}

    def fake_run(cmd, cwd=None, check=False, **kwargs):  # noqa: ANN001 - subprocess.run's shape
        seen["cmd"] = cmd
        seen["cwd"] = cwd
        seen["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout="shows  123 files  unchanged\n")

    monkeypatch.setattr(daemon_module.subprocess, "run", fake_run)
    runner = SubprocessRunner(library.settings, extra_args=("--apply",))
    assert runner(("sync", "--source", "shows")) == 0

    cmd = seen["cmd"]
    assert cmd[:3] == [sys.executable, "-m", "mediaforge"]
    assert "--root" in cmd and "--apply" in cmd
    assert cmd[3:5] == ["sync", "--source"]
    assert seen["cwd"] == str(library.settings.repo_root)


def test_the_probe_asks_a_child_named_drift(tmp_path: Path, monkeypatch) -> None:
    """The comparison is a command you can type, because the daemon opens nothing."""
    library = build_library(tmp_path)
    seen: dict[str, object] = {}

    def fake_run(cmd, cwd=None, check=False, **kwargs):  # noqa: ANN001 - subprocess.run's shape
        seen["cmd"] = cmd
        return SimpleNamespace(
            returncode=0,
            stdout='{"roots": {"shows": "changed", "anime": "unchanged"}, "reasons": {}}',
            stderr="",
        )

    monkeypatch.setattr(daemon_module.subprocess, "run", fake_run)
    answer = daemon_module.SubprocessSignatureProbe(library.settings)()
    assert answer == {"shows": "changed", "anime": "unchanged"}
    assert seen["cmd"][3:5] == ["drift", "--json"]


@pytest.mark.parametrize(
    "done",
    [
        SimpleNamespace(returncode=1, stdout="", stderr="config: MF_CLONE_ROOT"),
        SimpleNamespace(returncode=0, stdout="shows  123 files  unchanged\n", stderr=""),
        SimpleNamespace(returncode=0, stdout='{"other": 1}', stderr=""),
    ],
    ids=["child-failed", "not-json", "no-roots-key"],
)
def test_a_probe_without_a_usable_answer_says_nothing(tmp_path: Path, monkeypatch, done) -> None:
    """``None`` is the only failure shape: the caller must fall back, not skip."""
    library = build_library(tmp_path)
    monkeypatch.setattr(
        daemon_module.subprocess, "run", lambda *a, **k: done  # noqa: ARG005 - shape
    )
    assert daemon_module.SubprocessSignatureProbe(library.settings)() is None


def test_the_supervisor_holds_no_state_and_takes_no_lock() -> None:
    """The contract, as text: nothing here may learn to open the database.

    A second writer in the supervisor would race the children for the lock and
    for the journal, and every log line would stop naming a command you can run.
    The ``InstanceGuard`` below is the one exception, and it is not a state lock:
    it is a process mutex over the *state directory*, so a second daemon exits
    instead of spawning a second set of children over the same journal.
    """
    source = Path(daemon_module.__file__).read_text(encoding="utf-8")
    body = source.split('"""', 2)[2]  # ignore the module docstring
    for forbidden in ("SqliteStateStore", "SingleInstanceLock", "Reconciler", "Pipeline"):
        assert forbidden not in body


# ── one instance, and what a run is for ─────────────────────────────────────


class Collector(logging.Handler):
    """Every line the daemon logs, with its level, for the assertions below."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[tuple[int, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append((record.levelno, record.getMessage()))

    def at(self, level: int) -> list[str]:
        return [text for seen, text in self.lines if seen == level]


def _observed(
    tmp_path: Path, clock: Clock, **overrides: object
) -> tuple[Daemon, Runner, Collector, Fixture]:
    library = build_library(tmp_path)
    daemon, runner, _signatures = _daemon(tmp_path, clock, library=library, **overrides)
    collector = Collector()
    logger = logging.getLogger(f"mediaforge.test.{id(collector)}")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.handlers = [collector]
    daemon.logger = logger
    return daemon, runner, collector, library


def test_one_guard_holds_a_state_directory_and_the_second_is_refused(tmp_path: Path) -> None:
    """Two daemons over one state dir each spawn children and fight for the lock."""
    guard = daemon_module.InstanceGuard.for_state_dir(tmp_path / "state")
    second = daemon_module.InstanceGuard.for_state_dir(tmp_path / "state")
    other = daemon_module.InstanceGuard.for_state_dir(tmp_path / "elsewhere")
    try:
        assert guard.acquire() is True
        assert second.acquire() is False
        assert other.acquire() is True
    finally:
        second.release()
        other.release()
        guard.release()
    # Released, so the name is free again - a crashed run must not wedge it.
    assert daemon_module.InstanceGuard.for_state_dir(tmp_path / "state").acquire() is True


def test_a_second_daemon_over_a_running_one_exits_locked(tmp_path: Path) -> None:
    daemon, runner, collector, library = _observed(tmp_path, Clock())
    held = daemon_module.InstanceGuard.for_state_dir(library.settings.state_dir)
    assert held.acquire()
    try:
        assert daemon.run() == EXIT_LOCKED
    finally:
        held.release()
    assert runner.calls == []
    assert any("another daemon already holds" in line for line in collector.at(logging.ERROR))


def test_a_batch_of_events_is_one_run_that_names_its_titles(tmp_path: Path) -> None:
    """Several files of one arrival must not become several runs - or several pages."""
    clock = Clock()
    daemon, runner, collector, library = _observed(tmp_path, clock, liveness_interval_s=0)
    daemon.tick()  # the startup full pass
    runner.calls.clear()
    collector.lines.clear()
    shows = library.source("shows")

    daemon.absorb(
        (
            Event(
                EventKind.CREATED,
                "shows",
                str(shows / "New Show (2024)" / "New Show (2024) - E01 1080p.mkv"),
            ),
            Event(
                EventKind.CREATED,
                "shows",
                str(shows / "New Show (2024)" / "New Show (2024) - E02 1080p.mkv"),
            ),
            Event(
                EventKind.CREATED,
                "shows",
                str(shows / "New Show (2024)" / "New Show (2024) - E03 1080p.mkv"),
            ),
            Event(EventKind.MODIFIED, "shows", str(shows / "Other Show (2020)" / "a.mkv")),
        )
    )
    clock.advance(11)
    daemon.tick()

    assert runner.calls == [("sync", "--source", "shows")]
    told = next(line for line in collector.at(logging.INFO) if "event(s) under" in line)
    assert told.startswith("shows: 4 event(s) under 2 title(s)")
    assert "'New Show (2024)'" in told and "'Other Show (2020)'" in told

    clock.advance(11)
    daemon.tick()
    assert runner.calls == [("sync", "--source", "shows")]  # and quiet again


def test_a_hint_outside_its_root_is_not_named(tmp_path: Path) -> None:
    """A path that the root does not contain names no title; the root still arms."""
    clock = Clock()
    daemon, runner, collector, _library = _observed(tmp_path, clock, liveness_interval_s=0)
    daemon.tick()
    runner.calls.clear()

    daemon.absorb((Event(EventKind.CREATED, "shows", r"C:\somewhere\else\a.mkv"),))
    clock.advance(11)
    daemon.tick()

    assert runner.calls == [("sync", "--source", "shows")]
    assert any("no title hint" in line for line in collector.at(logging.INFO))


def test_the_child_report_reaches_the_daemon_log(tmp_path: Path, monkeypatch) -> None:
    """The run's own words are the answer to "what did it touch"."""
    library = build_library(tmp_path)
    collector = Collector()
    logger = logging.getLogger(f"mediaforge.test.runner.{id(collector)}")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.handlers = [collector]
    output = (
        "shows      streaming_community   0.92  123 files   2 ops  applied (created 2)\n"
        "  created Jellyfin/Shows/New Show (2024)/New Show (2024) - E01 1080p.mkv\n"
        "\n"
        "art: 9 item(s) hold their covers in the clone, 9 written this run\n"
    )

    def fake_run(*args, **kwargs):  # noqa: ANN002, ANN003 - subprocess.run's shape
        assert kwargs["stdout"] is daemon_module.subprocess.PIPE
        return SimpleNamespace(returncode=0, stdout=output)

    monkeypatch.setattr(daemon_module.subprocess, "run", fake_run)
    assert SubprocessRunner(library.settings, logger=logger)(("sync", "--source", "shows")) == 0

    summary = collector.at(logging.INFO)
    assert any(line.startswith("sync | shows      streaming_community") for line in summary)
    assert any(line.startswith("sync | art: 9 item(s)") for line in summary)
    detail = collector.at(logging.DEBUG)
    assert any("created Jellyfin/Shows/New Show (2024)" in line for line in detail)


# ── an orphan is not a daemon ────────────────────────────────────────────────


def test_the_pid_check_answers_about_a_live_and_a_finished_process() -> None:
    assert daemon_module.pid_alive(os.getpid()) is True
    finished = subprocess.Popen([sys.executable, "-c", "pass"])  # noqa: S603 - argv
    finished.wait(timeout=30)
    assert daemon_module.pid_alive(finished.pid) is False
    assert daemon_module.pid_alive(0) is False


def test_an_unsupervised_daemon_watches_nothing(tmp_path: Path) -> None:
    settings = build_library(tmp_path).settings
    assert daemon_module.SupervisorWatch.from_settings(settings, on_gone=lambda: None) is None


def test_a_daemon_exits_when_the_supervisor_that_started_it_is_gone(tmp_path: Path) -> None:
    """An orphan holds the state directory, so the next supervisor could never start.

    Measured 2026-12-10: killing the supervisor's pwsh left the daemon alive and
    every restart of the task answered "another daemon already holds" until the
    orphan itself was killed by hand.
    """
    gone = 999_999  # an id Windows never hands out, so the answer cannot change
    daemon, _runner, _ = _daemon(
        tmp_path, Clock(), supervisor_pid=gone, liveness_interval_s=0.0
    )
    assert daemon.run() == EXIT_OK
    assert daemon.stop.is_set()
    assert daemon.stats.failures == 0

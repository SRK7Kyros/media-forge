"""The command line.

Two verbs do the work (``sync`` and ``sweep``) and ``daemon`` decides when to run
them; the rest exist to make the tool auditable before and after it runs:
``plan`` shows what would happen, ``verify`` proves what did, ``status`` and
``plugins`` explain the current state, and ``jellyfin-check`` fills in the
library ids.
"""

from __future__ import annotations

import argparse
import json
import shutil
import signal
import sys
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from . import (
    __version__,
    anibridge,
    anime_identity,
    anime_layout,
    anime_map,
    drift,
    expectations,
    fsutil,
    posters,
    thumbs,
    title_identity,
    tmdb_structure,
    tvdb_specials,
)
from . import jikan as jikan_module
from .anime_map import FixtureError
from .config import (
    LIBRARIES,
    ConfigError,
    Settings,
    load_settings,
    merged_env,
    validate,
)
from .daemon import Daemon, SubprocessRunner
from .exitcodes import EXIT_CONFIG, EXIT_LOCKED, EXIT_OK, EXIT_PROBLEMS, EXIT_UNREACHABLE
from .fold_completion import FoldCompletion, FoldResult
from .jellyfin import HttpJellyfinClient, ItemRef, JellyfinError
from .jellyfin_audit import (
    GhostItem,
    dangling_items,
    describe_foreign,
    describe_ghost,
    foreign_locations,
)
from .jellyfin_refresh import Refresher
from .linker import Linker
from .liveness import LivenessSweeper, SweepResult
from .logging_setup import configure
from .naming import derived, films
from .pipeline import Pipeline, RootOutcome, SyncReport, inspect_sources, plugin_dir
from .plugin_loader import load_plugins
from .state import SingleInstanceLock, SqliteStateStore
from .title_match import title_score
from .verify import Verifier, summarise

# ── bootstrap ────────────────────────────────────────────────────────────────


def _load(args: argparse.Namespace) -> Settings:
    base = Path(args.root) if getattr(args, "root", None) else None
    settings = load_settings(base)
    for warning in validate(settings):
        print(f"warning: {warning}", file=sys.stderr)
    return settings


def _open_store(settings: Settings) -> SqliteStateStore:
    return SqliteStateStore(settings.state_dir / "mediaforge.db")


def _lock(settings: Settings) -> SingleInstanceLock:
    return SingleInstanceLock(settings.state_dir / "mediaforge.lock")


def _emit(args: argparse.Namespace, payload: Any, lines: Sequence[str]) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
    else:
        print("\n".join(lines))


# ── formatting ───────────────────────────────────────────────────────────────


def _stamp(ts: object) -> str:
    if not ts:
        return "-"
    try:
        return datetime.fromtimestamp(float(ts)).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return str(ts)


def _root_line(outcome: RootOutcome) -> str:
    head = f"{outcome.root_id:<9} {outcome.plugin_id or '-':<22} {outcome.confidence:4.2f}"
    if outcome.error:
        return f"{head}  error  {_first_line(outcome.error)}"
    if outcome.unchanged:
        return f"{head}  {outcome.scanned:>5} files  unchanged"
    counts = outcome.result.counts if outcome.result else {}
    bits = ", ".join(
        f"{key} {counts[key]}"
        for key in (
            "created",
            "repointed",
            "adopted",
            "superseded",
            "pruned",
            "kept",
            "nfo_written",
            "errors",
        )
        if counts.get(key)
    )
    verdict = outcome.result.outcome if outcome.result else "planned"
    detail = f"  ({bits})" if bits else ""
    return f"{head}  {outcome.scanned:>5} files  {outcome.op_count:>4} ops  {verdict}{detail}"


def _first_line(text: str) -> str:
    return text.splitlines()[0] if text else ""


def _op_lines(outcome: RootOutcome, limit: int | None) -> list[str]:
    if not outcome.plan:
        return []
    lines: list[str] = []
    ops = outcome.plan.ops if limit is None else outcome.plan.ops[:limit]
    for op in ops:
        detail = op.detail_dict()
        reason = detail.get("reason") or detail.get("relative") or ""
        suffix = f"  [{reason}]" if reason and op.kind != "NFO_WRITE" else ""
        lines.append(f"  {op.kind:<12} {op.target_path}{suffix}")
    if limit is not None and len(outcome.plan.ops) > limit:
        lines.append(f"  ... and {len(outcome.plan.ops) - limit} more")
    return lines


def _sync_payload(report: SyncReport, *, dry_run: bool) -> dict[str, Any]:
    roots = []
    for outcome in report.roots:
        entry: dict[str, Any] = {
            "root_id": outcome.root_id,
            "plugin_id": outcome.plugin_id,
            "confidence": round(outcome.confidence, 4),
            "files": outcome.scanned,
            "ops": outcome.op_count,
            "unchanged": outcome.unchanged,
            "error": outcome.error,
        }
        if outcome.result:
            entry["outcome"] = outcome.result.outcome
            entry["counts"] = outcome.result.counts
            entry["libraries"] = sorted(outcome.result.libraries)
            entry["errors"] = outcome.result.errors
        roots.append(entry)
    return {"dry_run": dry_run, "roots": roots, "errors": report.errors}


# ── commands ─────────────────────────────────────────────────────────────────


def _cmd_init(args: argparse.Namespace) -> int:
    settings = load_settings(Path(args.root) if getattr(args, "root", None) else None)
    created: list[str] = []
    for library in LIBRARIES:
        path = settings.clone_root / settings.library_dirs[library]
        if fsutil.make_dirs(path):
            created.append(str(path))
    for path in (settings.state_dir, settings.log_dir):
        if fsutil.make_dirs(path):
            created.append(str(path))

    env_target = settings.repo_root / ".env"
    example = settings.repo_root / "example.env"
    if not env_target.exists() and example.exists():
        shutil.copyfile(example, env_target)
        created.append(str(env_target))

    lines = [f"clone root   {settings.clone_root}"]
    lines += [f"created      {path}" for path in created] or [
        "created      nothing (already present)"
    ]
    lines += [
        f"state dir    {settings.state_dir}",
        "",
        "next:",
        "  1. edit .env (sources, clone root, Jellyfin api key)",
        "  2. mediaforge plugins      # confirm each root is recognised",
        "  3. mediaforge plan         # read the full diff, write nothing",
        "  4. mediaforge sync         # create the links and NFOs",
        "  5. Install-MediaForgeTask  # or: mediaforge daemon",
    ]
    _emit(args, {"clone_root": str(settings.clone_root), "created": created}, lines)
    return EXIT_OK


def _run_sync(
    args: argparse.Namespace,
    *,
    dry_run: bool | None,
    list_ops: bool,
    trigger: str,
    all_ops: bool = False,
    full: bool = False,
) -> int:
    settings = _load(args)
    effective_dry_run = settings.dry_run if dry_run is None else dry_run
    logger = configure(settings)
    store = _open_store(settings)
    lock = _lock(settings)
    if not lock.acquire():
        print(
            f"another mediaforge holds {lock.path}; stop it or wait for it to finish",
            file=sys.stderr,
        )
        store.close()
        return EXIT_LOCKED
    only = getattr(args, "only", None) or None
    if only and full:
        print(
            "--only writes inside one title, so it cannot also run the "
            "clone-tree sweep",
            file=sys.stderr,
        )
        full = False
    try:
        pipeline = Pipeline(settings, store, Linker(settings.link_mode), dry_run=effective_dry_run)
        root_ids = tuple(args.source) if getattr(args, "source", None) else None
        report = pipeline.sync(root_ids=root_ids, trigger=trigger, only=only)

        lines = [
            f"media-forge {__version__}  {'dry run' if effective_dry_run else 'apply'}"
        ]
        lines += [_root_line(outcome) for outcome in report.roots]
        for outcome in report.roots:
            if outcome.error:
                continue
            error_lines = outcome.result.errors if outcome.result else []
            warnings = outcome.plan.warnings if outcome.plan else []
            for warning in warnings:
                lines.append(f"  warning: {warning}")
            for error in error_lines:
                lines.append(f"  error: {error}")
        if list_ops:
            for outcome in report.roots:
                listed = _op_lines(outcome, None if all_ops else _limit(args))
                if listed:
                    lines.append("")
                    lines.append(f"{outcome.root_id}:")
                    lines += listed
        elif effective_dry_run:
            for outcome in report.roots:
                listed = _op_lines(outcome, _limit(args))
                if listed:
                    lines.append("")
                    lines.append(
                        f"{outcome.root_id} (first {_limit(args)} ops, use 'plan' for all):"
                    )
                    lines += listed

        swept: SweepResult | None = None
        if full:
            sweeper = LivenessSweeper(
                settings, store, Linker(settings.link_mode), dry_run=effective_dry_run
            )
            # A full pass starts from a timer as often as from a person, so the
            # clone-tree walk keeps its own schedule here; a bare `sweep` is the
            # way to ask for it now.
            swept = sweeper.sweep(grace_s=0.0, force_tree=False)
            for path in swept.pruned:
                lines.append(f"  pruned {path} (source gone)")
            for error in swept.errors:
                lines.append(f"  warning: {error}")
            if swept.tree_continues:
                lines.append(f"  {_tree_continues(swept)}")
            elif swept.tree_walked:
                lines.append(f"  {_tree_finished(swept)}")

        folds = _complete_folds(settings, store, effective_dry_run)
        lines += _fold_lines(folds, dry_run=effective_dry_run)

        if not effective_dry_run and any(not outcome.unchanged for outcome in report.roots):
            art = _art_now(settings, store, logger, libraries=report.libraries, only=only)
            if art:
                written = sum(1 for outcome in art if outcome.status == posters.WROTE)
                lines.append(
                    f"art: {len(art)} item(s) hold their covers in the clone, "
                    f"{written} written this run"
                )

        refreshed = False
        if not effective_dry_run and not only:
            refreshed = _refresh_now(settings, store, logger)
        if refreshed:
            lines.append("jellyfin: refresh requested")
        if only and not effective_dry_run:
            lines.append(
                "jellyfin: no library refresh requested (--only); refresh the "
                "title's item instead"
            )

        payload = _sync_payload(report, dry_run=effective_dry_run)
        if swept is not None:
            payload["sweep"] = _sweep_payload(swept, dry_run=effective_dry_run)
        payload["folds"] = _fold_payload(folds, dry_run=effective_dry_run)
        _emit(args, payload, lines)
        return EXIT_OK if report.ok else EXIT_PROBLEMS
    finally:
        store.close()
        lock.release()


def _limit(args: argparse.Namespace) -> int:
    return int(getattr(args, "limit", 40) or 40)


def _complete_folds(
    settings: Settings, store: SqliteStateStore, dry_run: bool
) -> FoldResult:
    return FoldCompletion(settings, store, dry_run=dry_run).run()


def _fold_lines(result: FoldResult, *, dry_run: bool) -> list[str]:
    verb = "would remove" if dry_run else "removed"
    lines = [
        f"  {verb} {path} (source tracked at another target)" for path in result.removed
    ]
    lines += [f"  kept {entry}" for entry in result.kept]
    lines += [f"  warning: {error}" for error in result.errors]
    return lines


def _fold_payload(result: FoldResult, *, dry_run: bool) -> dict[str, Any]:
    return {
        "dry_run": dry_run,
        "removed": list(result.removed),
        "kept": list(result.kept),
        "errors": list(result.errors),
        "libraries": sorted(result.libraries),
    }


def _refresh_now(settings: Settings, store: SqliteStateStore, logger) -> bool:
    """One-shot runs refresh immediately instead of waiting out the debounce."""
    if not settings.jellyfin_refresh or not settings.jellyfin_api_key:
        return False
    client = HttpJellyfinClient(
        settings.jellyfin_url, settings.jellyfin_api_key, timeout_s=5.0
    )
    refresher = Refresher(
        store,
        client,
        library_ids=settings.jellyfin_lib_ids,
        debounce_s=0.0,
        timeout_s=settings.jellyfin_timeout_s,
    )
    outcome = refresher.tick()
    if outcome is None:
        return False
    if not outcome.accepted:
        logger.warning("jellyfin refresh not accepted: %s", outcome.error)
    return outcome.accepted


def _cmd_sync(args: argparse.Namespace) -> int:
    dry_run = True if args.dry_run else (False if args.apply else None)
    return _run_sync(
        args,
        dry_run=dry_run,
        list_ops=False,
        trigger=getattr(args, "trigger", "manual"),
        full=getattr(args, "full", False),
    )


def _cmd_plan(args: argparse.Namespace) -> int:
    return _run_sync(args, dry_run=True, list_ops=True, trigger="plan", all_ops=True)


def _cmd_drift(args: argparse.Namespace) -> int:
    """Answer "did anything move while I was down" without planning or writing."""
    settings = _load(args)
    database = settings.state_dir / "mediaforge.db"
    store = _open_store(settings) if database.is_file() else None
    try:
        rows = drift.measure(settings, store)
    finally:
        if store is not None:
            store.close()
    lines = [
        f"{row.root_id:<9} {row.state:<10} {row.reason}".rstrip() for row in rows
    ]
    _emit(
        args,
        {
            "roots": drift.as_states(rows),
            "reasons": {row.root_id: row.reason for row in rows if row.reason},
        },
        lines,
    )
    return EXIT_OK


def _sweep_payload(result: SweepResult, *, dry_run: bool) -> dict[str, Any]:
    return {
        "dry_run": dry_run,
        "pruned": list(result.pruned),
        "errors": list(result.errors),
        "kept_titles": list(result.kept),
        "libraries": sorted(result.libraries),
        "paused_roots": sorted(result.paused_roots),
        "rows": {
            "folders": result.row_folders,
            "entries": result.row_entries,
            "continues": result.row_continues,
            "seconds": round(result.row_seconds, 3),
            "ops": result.row_ops,
            "ops_per_second": _rate(result.row_ops, result.row_seconds),
        },
        "tree": {
            "walked": result.tree_walked,
            "links": result.tree_links,
            "continues": result.tree_continues,
            "seconds": round(result.tree_seconds, 3),
            "ops": result.tree_ops,
            "ops_by_library": dict(result.tree_ops_by_library),
            "ops_per_second": _ops_per_second(result),
        },
    }


def _rate(ops: int | None, seconds: float) -> int | None:
    if ops is None or seconds <= 0:
        return None
    return int(ops / seconds)


def _ops_per_second(result: SweepResult) -> int | None:
    return _rate(result.tree_ops, result.tree_seconds)


def _cost(ops: int | None, seconds: float) -> str:
    rate = _rate(ops, seconds)
    if ops is None or rate is None:
        return ""
    return f"{ops:,} file operations, {rate:,}/s over {seconds:.1f} s"


def _tree_cost(result: SweepResult) -> str:
    return _cost(result.tree_ops, result.tree_seconds)


def _tree_continues(result: SweepResult) -> str:
    cost = _tree_cost(result)
    measured = f" ({cost})" if cost else ""
    return (
        f"clone-tree walk examined {result.tree_links} entries{measured} and continues "
        "on the next sweep"
    )


def _tree_finished(result: SweepResult) -> str:
    if not result.tree_walked:
        return ""
    cost = _tree_cost(result)
    measured = f" ({cost})" if cost else ""
    return f"clone-tree walk examined {result.tree_links} entries{measured}"


def _row_line(result: SweepResult) -> str:
    cost = _cost(result.row_ops, result.row_seconds)
    measured = f" ({cost})" if cost else ""
    text = (
        f"liveness pass examined {result.row_entries:,} entries in "
        f"{result.row_folders:,} folders{measured}"
    )
    if result.row_continues:
        text += " and continues on the next sweep"
    return text


def _sweep_lines(result: SweepResult, *, grace: float) -> list[str]:
    lines: list[str] = []
    if result.pruned or result.errors or result.paused_roots or result.kept:
        lines += [f"pruned {path} (source gone)" for path in result.pruned]
        lines += [f"warning: {error}" for error in result.errors]
        lines += [f"kept {entry}" for entry in result.kept]
        for root_id in sorted(result.paused_roots):
            lines.append(
                f"pruning paused for {root_id}: its path is not readable, so nothing under "
                "it is removed until it comes back"
            )
    else:
        lines.append("no dangling entries")
    if result.row_folders:
        lines.append(_row_line(result))
    if result.tree_continues:
        lines.append(_tree_continues(result))
    elif result.tree_walked:
        lines.append(_tree_finished(result))
    return lines


def _cmd_sweep(args: argparse.Namespace) -> int:
    settings = _load(args)
    logger = configure(settings)
    store = _open_store(settings)
    lock = _lock(settings)
    if not lock.acquire():
        print(
            f"another mediaforge holds {lock.path}; stop it or wait for it to finish",
            file=sys.stderr,
        )
        store.close()
        return EXIT_LOCKED

    dry_run = True if args.dry_run else (False if args.apply else settings.dry_run)
    grace = settings.liveness_grace_s if args.grace is None else max(0.0, args.grace)
    # A person typing `sweep` wants the tree repaired now; a timer asking every
    # 30 s must defer to the tree pass's own schedule instead of walking 16 000
    # entries each time.
    force_tree = not args.tree_due
    try:
        sweeper = LivenessSweeper(
            settings, store, Linker(settings.link_mode), dry_run=dry_run
        )
        result = sweeper.sweep(grace_s=grace, force_tree=force_tree, force_rows=force_tree)
        # A one-shot run has no earlier observation to compare against, so the
        # first pass can only start the clock. Waiting the window once is what
        # makes the command actually able to prune, and it is bounded by the
        # configured grace (2 s by default).
        if grace > 0 and sweeper.pending:
            _stop_event().wait(grace)
            result = sweeper.sweep(
                grace_s=grace, force_tree=force_tree, force_rows=force_tree
            )
        folds = _complete_folds(settings, store, dry_run)
        lines = [f"media-forge {__version__}  {'dry run' if dry_run else 'apply'}"]
        lines += _sweep_lines(result, grace=grace)
        lines += _fold_lines(folds, dry_run=dry_run)
        payload = _sweep_payload(result, dry_run=dry_run)
        payload["folds"] = _fold_payload(folds, dry_run=dry_run)
        if folds.removed and not dry_run and _refresh_now(settings, store, logger):
            lines.append("jellyfin: refresh requested")
        _emit(args, payload, lines)
        return EXIT_OK if not result.errors and not folds.errors else EXIT_PROBLEMS
    finally:
        store.close()
        lock.release()


def _cmd_daemon(args: argparse.Namespace) -> int:
    """Run the verbs on a clock. It writes nothing and holds no lock.

    Every action is a child process, so a plugin that dies takes one run down
    and every log line names a command that can be typed by hand.
    """
    settings = _load(args)
    logger = configure(settings)
    extra: tuple[str, ...] = ()
    if args.dry_run:
        extra = ("--dry-run",)
    elif args.apply:
        extra = ("--apply",)
    daemon = Daemon(
        settings,
        runner=SubprocessRunner(settings, extra_args=extra, logger=logger),
        logger=logger,
        stop=_stop_event(),
    )
    return daemon.run()


def _stop_event() -> threading.Event:
    stop = threading.Event()

    def handler(_signum: int, _frame: object) -> None:
        stop.set()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        candidate = getattr(signal, name, None)
        if candidate is None:
            continue
        try:
            signal.signal(candidate, handler)
        except (OSError, ValueError):
            continue
    return stop


def _cmd_status(args: argparse.Namespace) -> int:
    settings = _load(args)
    store = _open_store(settings)
    try:
        libraries = store.counts_by_library()
        roots = store.roots()
        runs = store.recent_runs(5)
        dirty = store.dirty_entries()
        pending = store.pending_count()
    finally:
        store.close()

    lines = [
        f"media-forge {__version__}",
        f"clone root   {settings.clone_root}",
    ]
    for source in settings.sources:
        lines.append(f"source       {source.root_id:<8} {source.path}")
    lines.append(f"dry run      {settings.dry_run}")
    sweep = (
        f"every {settings.liveness_interval_s:g}s"
        if settings.liveness_interval_s > 0
        else "off"
    )
    lines.append(
        f"links        {settings.link_mode} "
        f"(sweep {sweep}, grace {settings.liveness_grace_s:g}s)"
    )
    lines.append(
        f"watch        {settings.watch_mode} "
        f"(settle {settings.settle_s:g}s, poll {settings.poll_interval_s:g}s)"
    )
    lines.append(
        f"jellyfin     {settings.jellyfin_url} "
        f"(refresh {'on' if settings.jellyfin_refresh else 'off'}, "
        f"key {'set' if settings.jellyfin_api_key else 'empty'})"
    )
    lines.append(f"state        {settings.state_dir}")
    lines.append("")
    if libraries:
        for library in LIBRARIES:
            counts = libraries.get(library)
            if not counts:
                continue
            parts = ", ".join(f"{name} {count}" for name, count in sorted(counts.items()))
            lines.append(f"library      {library:<7} {parts}")
    else:
        lines.append("library      (no links recorded yet)")
    if pending:
        lines.append(f"pending      {pending} row(s) from an interrupted run")
    if dirty:
        lines.append(
            "dirty        " + ", ".join(f"{lib} since {_stamp(ts)}" for lib, ts in dirty)
        )
    lines.append("")
    if roots:
        for row in roots:
            lines.append(
                f"root         {row['root_id']:<8} {row['last_plugin_id'] or '-':<22} "
                f"last scan {_stamp(row['last_scan_ts'])} "
                f"sig {str(row['last_signature'] or '-')[:12]}"
            )
    if runs:
        lines.append("")
        for row in runs:
            counts = ", ".join(
                f"{key} {row[key]}"
                for key in ("created", "repointed", "pruned", "nfo_written", "errors")
                if row.get(key)
            )
            lines.append(
                f"run #{row['run_id']:<4} {_stamp(row['started_ts'])} "
                f"{row['trigger']:<6} {row['outcome'] or 'running':<11} "
                f"{counts or 'no changes'}"
            )

    payload = {
        "version": __version__,
        "clone_root": str(settings.clone_root),
        "sources": {s.root_id: str(s.path) for s in settings.sources},
        "dry_run": settings.dry_run,
        "jellyfin": {
            "url": settings.jellyfin_url,
            "refresh": settings.jellyfin_refresh,
            "key_set": bool(settings.jellyfin_api_key),
            "dirty": [lib for lib, _ in dirty],
        },
        "libraries": libraries,
        "pending": pending,
        "roots": roots,
        "runs": runs,
    }
    _emit(args, payload, lines)
    return EXIT_OK


def _cmd_verify(args: argparse.Namespace) -> int:
    settings = _load(args)
    store = _open_store(settings)
    try:
        report = Verifier(settings, store, Linker(settings.link_mode)).run(
            include_orphans=not args.no_orphans
        )
    finally:
        store.close()
    lines = summarise(report, limit=int(args.limit))
    payload = {
        "tracked": report.tracked,
        "healthy": report.healthy,
        "clone_files": report.scanned_clone_files,
        "missing_source": [r.target_path for r in report.missing_source],
        "missing_target": [r.target_path for r in report.missing_target],
        "not_linked": [r.target_path for r in report.not_linked],
        "inode_changed": [r.target_path for r in report.inode_changed],
        "missing_nfo": [r.target_path for r in report.missing_nfo],
        "pending": len(report.pending),
        "orphans": report.orphan_files,
        "ok": report.ok,
    }
    _emit(args, payload, lines)
    return EXIT_OK if report.ok else EXIT_PROBLEMS


def _cmd_plugins(args: argparse.Namespace) -> int:
    settings = _load(args)
    plugins = load_plugins(plugin_dir(settings))
    lines = [f"plugin directory {plugin_dir(settings)}"]
    for loaded in plugins:
        state = "ok" if loaded.ok else f"invalid: {loaded.error}"
        identifier = loaded.plugin_id
        version = getattr(loaded.module, "version", "-") if loaded.module else "-"
        priority = getattr(loaded.module, "priority", "-") if loaded.module else "-"
        library = getattr(loaded.module, "default_library", "-") if loaded.module else "-"
        lines.append(
            f"  {identifier:<24} v{version:<4} priority {priority:<3} "
            f"library {library:<6} {state}"
        )
    if not plugins:
        lines.append("  (no plugin modules found)")

    outcomes = inspect_sources(settings, plugins)
    lines.append("")
    for outcome in outcomes:
        lines.append(f"root {outcome.root_id} ({_source_path(settings, outcome.root_id)})")
        if outcome.error:
            for line in outcome.error.splitlines():
                lines.append(f"  {line}")
            continue
        for candidate in outcome.candidates:
            mark = "*" if candidate.plugin_id == outcome.plugin_id else " "
            detail = "; ".join(candidate.reasons) or "no reasons"
            lines.append(
                f" {mark} {candidate.plugin_id:<24} {candidate.confidence:4.2f}  {detail}"
            )
        lines.append(
            f"   -> {outcome.plugin_id} at {outcome.confidence:.2f} "
            f"(floor {settings.plugin_min_confidence:.2f})"
        )

    payload = {
        "plugin_dir": str(plugin_dir(settings)),
        "plugins": [
            {
                "id": loaded.plugin_id,
                "ok": loaded.ok,
                "error": loaded.error,
                "path": str(loaded.path),
            }
            for loaded in plugins
        ],
        "roots": [
            {
                "root_id": outcome.root_id,
                "plugin_id": outcome.plugin_id,
                "confidence": outcome.confidence,
                "error": outcome.error,
                "candidates": [
                    {
                        "plugin_id": candidate.plugin_id,
                        "confidence": candidate.confidence,
                        "reasons": list(candidate.reasons),
                        "error": candidate.error,
                    }
                    for candidate in outcome.candidates
                ],
            }
            for outcome in outcomes
        ],
    }
    _emit(args, payload, lines)
    return EXIT_OK if all(not outcome.error for outcome in outcomes) else EXIT_PROBLEMS


def _source_path(settings: Settings, root_id: str) -> str:
    for source in settings.sources:
        if source.root_id == root_id:
            return str(source.path)
    return "-"


def _cmd_jellyfin_check(args: argparse.Namespace) -> int:
    settings = _load(args)
    if not settings.jellyfin_api_key:
        print(
            "MF_JELLYFIN_API_KEY is empty: create an API key in Jellyfin's dashboard "
            "(Administration -> API Keys) and put it in .env",
            file=sys.stderr,
        )
        return EXIT_CONFIG
    client = HttpJellyfinClient(
        settings.jellyfin_url, settings.jellyfin_api_key, timeout_s=5.0
    )
    if not client.available():
        print(f"Jellyfin is not answering at {settings.jellyfin_url}", file=sys.stderr)
        return EXIT_UNREACHABLE
    try:
        libraries = client.libraries()
    except JellyfinError as exc:
        print(f"cannot read Jellyfin libraries: {exc}", file=sys.stderr)
        return EXIT_UNREACHABLE

    lines = [f"Jellyfin at {settings.jellyfin_url}"]
    for library in libraries:
        locations = ", ".join(library.locations) or "-"
        lines.append(
            f"  {library.name:<24} {library.collection_type or '-':<8} "
            f"{library.item_id:<32} {locations}"
        )

    mapping = _map_libraries(settings, libraries)
    lines.append("")
    lines.append("add these to .env:")
    for library, item_id in mapping.items():
        lines.append(f"MF_JELLYFIN_LIB_{library.upper()}={item_id}")
    missing = [library for library in LIBRARIES if library not in mapping]

    foreign = foreign_locations(settings, libraries, mapping)
    ghosts: list[GhostItem] = []
    item_errors: list[str] = []
    if not args.no_ghosts:
        items_by_library: dict[str, list[ItemRef]] = {}
        for library, item_id in mapping.items():
            try:
                items_by_library[library] = client.item_paths(item_id)
            except JellyfinError as exc:
                item_errors.append(f"{library}: cannot list items: {exc}")
        ghosts = dangling_items(items_by_library)

    # A ghost is an observation, not a verdict: Jellyfin's item list is not this
    # tool's to clean, and `--no-ghosts` must not turn a red check green. What
    # makes the check fail is the library's *definition* disagreeing with the
    # clone root, or an item list that could not be read at all.
    problems = missing or foreign or item_errors
    if foreign:
        lines.append("")
        lines.append("locations outside the one-way sync:")
        lines.extend(f"  {describe_foreign(entry)}" for entry in foreign)
    if ghosts:
        lines.append("")
        lines.append(f"items Jellyfin lists whose path no longer resolves: {len(ghosts)}")
        lines.extend(f"  {describe_ghost(entry)}" for entry in ghosts[: int(args.limit)])
        if len(ghosts) > int(args.limit):
            lines.append(f"  ... and {len(ghosts) - int(args.limit)} more")
    if item_errors:
        lines.append("")
        lines.append("cannot walk the item list:")
        lines.extend(f"  {error}" for error in item_errors)
    if missing:
        lines.append("")
        lines.append(f"unmatched: {', '.join(missing)} (name the library folder accordingly)")
    if foreign or ghosts or item_errors:
        lines.append("")
        lines.append("nothing was changed: this command only reads")

    payload = {
        "libraries": [
            {
                "name": lib.name,
                "type": lib.collection_type,
                "id": lib.item_id,
                "locations": list(lib.locations),
            }
            for lib in libraries
        ],
        "env": {f"MF_JELLYFIN_LIB_{k.upper()}": v for k, v in mapping.items()},
        "unmatched": missing,
        "foreign_locations": [
            {"library": entry.library, "expected": entry.expected, "path": entry.actual}
            for entry in foreign
        ],
        "ghosts": [
            {
                "library": entry.library,
                "id": entry.item_id,
                "name": entry.name,
                "type": entry.kind,
                "path": entry.path,
            }
            for entry in ghosts
        ],
        "item_errors": item_errors,
        "ok": not problems,
    }
    _emit(args, payload, lines)
    return EXIT_OK if not problems else EXIT_PROBLEMS


def _map_libraries(settings: Settings, libraries: list) -> dict[str, str]:
    """Match Jellyfin's virtual folders to this tool's three libraries by name."""
    mapping: dict[str, str] = {}
    wanted = {
        library: settings.library_dirs[library].lower() for library in LIBRARIES
    }
    for library, wanted_name in wanted.items():
        for ref in libraries:
            if ref.name.strip().lower() == wanted_name:
                mapping[library] = ref.item_id
                break
    for library, collection in (
        ("movies", "movies"),
        ("shows", "tvshows"),
    ):
        if library in mapping:
            continue
        for ref in libraries:
            if ref.collection_type == collection or ref.collection_type == collection.rstrip("s"):
                mapping[library] = ref.item_id
                break
    return mapping


def _cmd_anime_seasons(args: argparse.Namespace) -> int:
    """Regenerate the season map from the committed TMDB fixture.

    Offline by default: the fixture is the input, the map is the output, and
    the network is never touched. ``--refresh`` re-fetches the fixture from
    TMDB first, which is the only path that needs ``MF_TMDB_API_KEY``.
    """
    settings = _load(args)
    repo = settings.repo_root
    fixture_path = (
        Path(args.fixture) if args.fixture else anime_map.default_fixture_path(repo)
    )
    map_path = Path(args.map) if args.map else anime_map.default_map_path(repo)

    if args.refresh:
        if anime_map.is_offline(repo):
            print("MF_OFFLINE is set: refusing to fetch", file=sys.stderr)
            return EXIT_CONFIG
        if args.date is not None:
            try:
                datetime.strptime(args.date, "%Y-%m-%d")
            except ValueError:
                print(f"bad --date {args.date!r}: want YYYY-MM-DD", file=sys.stderr)
                return EXIT_CONFIG
        api_key = anime_map.tmdb_api_key(repo)
        if not api_key:
            print(
                "MF_TMDB_API_KEY is empty: create a TMDB API key "
                "(https://www.themoviedb.org/settings/api) and put it in .env",
                file=sys.stderr,
            )
            return EXIT_CONFIG
        fetched = args.date or datetime.now().date().isoformat()
        try:
            document = anime_map.fetch_fixture(api_key, fetched=fetched)
        except anime_map.FixtureError as exc:
            print(f"tmdb: {exc}", file=sys.stderr)
            return EXIT_UNREACHABLE
        fixture_changed = anime_map.write_if_changed(
            fixture_path, anime_map.render_fixture(document)
        )
    else:
        if args.date is not None:
            print("--date needs --refresh", file=sys.stderr)
            return EXIT_CONFIG
        fetched = None
        fixture_changed = False

    try:
        fixture = anime_map.load_fixture(fixture_path)
    except FixtureError as exc:
        print(f"fixture: {exc}", file=sys.stderr)
        return EXIT_PROBLEMS
    if fetched is not None and fixture.fetched != fetched:
        print(
            f"fixture: fetched date {fixture.fetched} != {fetched}",
            file=sys.stderr,
        )
        return EXIT_PROBLEMS

    rendered = anime_map.render(anime_map.build_document(fixture))
    map_changed = anime_map.write_if_changed(map_path, rendered)

    episodes = sum(len(snapshot.episodes) for snapshot in fixture.seasons)
    lines = [
        f"fixture    {fixture_path}  {len(fixture.seasons)} seasons, "
        f"{episodes} episodes, fetched {fixture.fetched}"
        + ("  (refreshed)" if fetched is not None else "")
        + ("  (changed)" if fixture_changed else ""),
        f"map        {map_path}"
        + ("  (rewrote)" if map_changed else "  (already current)"),
    ]
    payload = {
        "fixture": str(fixture_path),
        "map": str(map_path),
        "seasons": len(fixture.seasons),
        "episodes": episodes,
        "fetched": fixture.fetched,
        "refreshed": fetched is not None,
        "fixture_changed": fixture_changed,
        "map_changed": map_changed,
    }
    _emit(args, payload, lines)
    return EXIT_OK


def _cmd_anime_layout(args: argparse.Namespace) -> int:
    """Derive ``plugins/anime_derived.json`` from MAL identity and the snapshot.

    Nothing here is hand-built: every source folder's anime id comes from the
    downloader's own page payload, its position inside its show from the pinned
    AniBridge mapping snapshot, and the season list itself from TMDB.  A folder
    that cannot be placed is a row in the report, never a guess.
    """
    settings = _load(args)
    repo = settings.repo_root
    cache = Path(args.cache) if args.cache else repo / "state" / "cache"
    try:
        source = Path(args.source) if args.source else _anime_source(settings)
    except ConfigError as exc:
        print(f"source: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    library = Path(args.library) if args.library else _anime_library(repo)
    if library is None:
        print(
            "no library.json: pass --library or set MF_ANIME_LIBRARY to the "
            "downloader's cache/library.json",
            file=sys.stderr,
        )
        return EXIT_CONFIG
    out = Path(args.out) if args.out else repo / "plugins" / "anime_derived.json"
    snapshot_path = (
        Path(args.snapshot) if args.snapshot else cache / "anibridge" / "mappings.json"
    )
    try:
        generated = (
            datetime.strptime(args.date, "%Y-%m-%d").date()
            if args.date
            else datetime.now().date()
        )
    except ValueError:
        print(f"bad --date {args.date!r}: want YYYY-MM-DD", file=sys.stderr)
        return EXIT_CONFIG

    try:
        snapshot = anibridge.load(
            snapshot_path,
            pinned=not args.allow_unpinned,
            today=generated,
        )
    except anibridge.SnapshotError as exc:
        print(f"snapshot: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    pages = anime_identity.Pages(cache / "animeunity", refresh=args.refresh)
    try:
        folders, refused = anime_identity.hydrate(source, library, pages)
    except anime_identity.IdentityError as exc:
        print(f"source: {exc}", file=sys.stderr)
        return EXIT_PROBLEMS

    offline = jikan_module.is_offline(repo) or args.offline
    client = jikan_module.Client(
        base=jikan_module.base_url(repo),
        key=jikan_module.api_key(repo),
        cache=cache / "jikan",
        offline=offline,
        refresh=args.refresh,
    )
    try:
        structure = tmdb_structure.client(
            repo, cache=cache / "tmdb", refresh=args.refresh, offline=offline
        )
    except tmdb_structure.TmdbError as exc:
        print(f"tmdb: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    rows: list[anime_layout.Row] = []
    releases: list[anime_layout.Release] = []
    for folder in folders:
        if folder.mal_id is None and folder.anilist_id is None:
            status = "arriving" if folder.arriving else "refused"
            detail = "arriving: no video yet" if folder.arriving else "no anime id"
            rows.append(
                anime_layout.Row(
                    folder.name,
                    None,
                    folder.ordinary,
                    status,
                    detail,
                    source_id=folder.source_id,
                )
            )
            continue
        facts = None
        proof = _anilist_proof(folder)
        if folder.mal_id is not None:
            try:
                facts = client.facts(folder.mal_id)
            except jikan_module.JikanError as exc:
                rows.append(
                    anime_layout.Row(
                        folder.name,
                        folder.mal_id,
                        folder.ordinary,
                        "refused",
                        str(exc),
                        source_id=folder.source_id,
                    )
                )
                continue
            proof = _proof(folder, facts)
        releases.append(
            anime_layout.Release(
                folder.name,
                facts,
                folder.ordinary,
                folder.labels,
                folder.specials,
                folder.source_id,
                proof,
                anilist_id=folder.anilist_id,
            )
        )
    for folder in refused:
        release, why = _by_title(
            folder, structure=structure, snapshot=snapshot, client=client
        )
        if release is not None:
            releases.append(release)
            continue
        detail = folder.reason or "refused"
        if why:
            detail = f"{detail}; a title search found no identity: {why}"
        rows.append(
            anime_layout.Row(
                folder.name,
                None,
                folder.ordinary,
                "refused",
                detail,
                source_id=folder.source_id,
                reason=folder.reason or detail,
            )
        )

    specials_path = (
        Path(args.specials) if args.specials else repo / "plugins" / "anime_specials.json"
    )
    try:
        specials = tvdb_specials.load(specials_path)
    except tvdb_specials.SpecialsError as exc:
        print(f"specials: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    layout = anime_layout.derive(
        releases, snapshot, structure, extra=rows, tvdb=specials
    )
    data = anime_layout.render_document(layout, generated=generated)

    if args.check:
        try:
            current = out.read_bytes()
        except FileNotFoundError:
            current = b""
        changed = current != data
        written = False
    else:
        changed = anime_layout.write(out, data)
        written = changed

    report_path = Path(args.report) if args.report else None
    if report_path is not None:
        text = anime_layout.report(
            layout, generated=generated, source=str(source), library=str(library)
        )
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(text, encoding="utf-8")

    expectations_path = (
        Path(args.expectations)
        if args.expectations
        else repo / "plugins" / "anime_refusals.json"
    )
    try:
        listed = expectations.load(expectations_path)
    except expectations.ExpectationsError as exc:
        print(f"expectations: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    reviewed = expectations.review(layout.refusals, listed)

    refusals = [row for row in layout.refusals]
    arrivals = [row for row in layout.rows if row.status == "arriving"]
    counts = Counter(row.status for row in layout.rows)
    lines = [
        f"source     {source}  {len(folders)} folder(s), "
        f"{sum(1 for folder in folders if folder.mal_id)} with a MAL id",
        f"library    {library}",
        f"snapshot   {snapshot_path}  {anibridge.summary(snapshot)}",
        f"layout     {out}  {len(layout.entries)} entrie(s) in {len(layout.tiles)} tile(s)"
        + ("  (rewrote)" if written else "  (already current)")
        + ("  (stale)" if args.check and changed else ""),
        f"api        jikan {client.requests} new / {client.cached} cached, "
        f"tmdb {structure.requests} new / {structure.cached} cached, "
        f"anime pages {pages.requests} new / {pages.cached} cached",
        f"expected   {expectations_path}  {len(listed)} reviewed refusal(s)",
        "rows       "
        + ", ".join(f"{status} {count}" for status, count in sorted(counts.items())),
    ]
    for row in refusals:
        lines.append(
            f"  refused  {row.folder}: {row.detail}  [{_verdict(row, reviewed)}]"
        )
    for entry in reviewed.stale:
        lines.append(
            f"  stale    {entry.folder}: no longer refuses - remove the line "
            f"from {expectations_path}"
        )
    for row in arrivals:
        lines.append(f"  arriving {row.folder}")
    payload = {
        "source": str(source),
        "library": str(library),
        "layout": str(out),
        "snapshot": str(snapshot_path),
        "written": written,
        "changed": changed,
        "generated": generated.isoformat(),
        "anibridge": layout.snapshot,
        "tiles": [
            {
                "tmdb": tile.show.id,
                "show": tile.show.name,
                "seasons": [list(pair) for pair in tile.show.seasons],
                "episodes": tile.show.total,
                "folders": [
                    {
                        "folder": member.release.folder,
                        "mal": member.release.mal_id,
                        "position": member.position,
                        "base": member.base,
                        "files": member.release.ordinary,
                        "evidence": member.evidence,
                    }
                    for member in tile.members
                ],
            }
            for tile in layout.tiles
        ],
        "rows": [
            {
                "folder": row.folder,
                "source_id": row.source_id,
                "mal": row.mal_id,
                "proof": row.proof,
                "files": row.files,
                "status": row.status,
                "detail": row.detail,
                "reason": row.reason,
                "base": row.base,
                "where": row.where,
                "tmdb": row.tmdb,
                "season": row.season,
                "evidence": row.evidence,
            }
            for row in layout.rows
        ],
        "requests": {
            "jikan": {"new": client.requests, "cached": client.cached},
            "tmdb": {"new": structure.requests, "cached": structure.cached},
            "anime_pages": {"new": pages.requests, "cached": pages.cached},
        },
        "expectations": {
            "path": str(expectations_path),
            "expected": [entry.folder for entry in reviewed.expected],
            "unexpected": [row.folder for row in reviewed.unmatched],
            "changed": [entry.folder for entry, _row in reviewed.changed],
            "stale": [entry.folder for entry in reviewed.stale],
            "problems": list(reviewed.problems),
        },
    }
    _emit(args, payload, lines)
    if reviewed.problems:
        return EXIT_PROBLEMS
    if args.check and changed:
        return EXIT_PROBLEMS
    return EXIT_OK


def _by_title(
    folder: anime_identity.Folder,
    *,
    structure: tmdb_structure.Source,
    snapshot: anibridge.Snapshot,
    client: jikan_module.Client,
) -> tuple[anime_layout.Release | None, str | None]:
    """Rank the titles a page states into one identity, or say why none was accepted.

    A page that states no title is not searched - there is nothing to rank - and the
    caller keeps the refusal it already has, with no extra line about a search that
    never happened.
    """
    if not folder.titles:
        return None, None
    try:
        found = title_identity.resolve(
            folder.titles,
            folder.kind,
            folder.year,
            films=structure.films,
            snapshot=snapshot,
            facts=client.facts,
        )
    except title_identity.IdentityUnresolved as exc:
        return None, str(exc)
    except (jikan_module.JikanError, tmdb_structure.TmdbError) as exc:
        return None, f"the lookup failed ({exc})"
    return (
        anime_layout.Release(
            folder.name,
            found.facts,
            folder.ordinary,
            folder.labels,
            folder.specials,
            folder.source_id,
            found.proof,
            anilist_id=found.anilist_id,
        ),
        None,
    )


def _verdict(row: anime_layout.Row, reviewed: expectations.Review) -> str:
    """How the reviewed list reads this refusal, in one word."""
    if any(entry.folder == row.folder for entry, _row in reviewed.changed):
        return "reason changed"
    if any(entry.folder == row.folder for entry in reviewed.expected):
        return "expected"
    return "unexpected"


def _proof(folder: anime_identity.Folder, facts: jikan_module.Facts) -> str:
    """The identity chain, in one cell: the page's own id, then the MAL entry it names."""
    phrases = [phrase for phrase in (facts.title, facts.title_english) if phrase]
    scored = [(title_score(folder.name, phrase), phrase) for phrase in phrases] or [(0.0, "?")]
    likeness, phrase = max(scored)
    return (
        f"{folder.source_id or '?'} -> MAL {facts.mal_id} {facts.title!r} "
        f"(folder name matches {phrase!r} at {likeness:.2f})"
    )


def _anilist_proof(folder: anime_identity.Folder) -> str:
    """The chain for a page that states no MAL id: the AniList id it does state."""
    return (
        f"{folder.source_id or '?'} -> anilist:{folder.anilist_id} "
        f"{folder.name!r} (the site's own payload states no mal_id)"
    )


def _anime_source(settings: Settings) -> Path:
    """The anime root: the one named ``animeunity``, or the only one there is."""
    for source in settings.sources:
        if source.root_id.casefold() == "animeunity":
            return source.path
    if len(settings.sources) == 1:
        return settings.sources[0].path
    raise ConfigError(
        "several source roots and none named animeunity: pass --source"
    )


def _anime_library(repo: Path) -> Path | None:
    configured = merged_env(repo).get("MF_ANIME_LIBRARY", "").strip()
    return Path(configured) if configured else None


def _art_identity(repo: Path) -> dict[str, tuple[str, str]]:
    """Folder name -> ``(kind, tmdb id)``, from the layout media-forge already ships.

    A derived record names its show; a film record names its film. Both live in
    ``plugins/anime_derived.json``, so a folder in either is identified without a
    name search - which is the only way a derived title (an arc, a part, a film
    inside the tv library) is found at all.
    """
    document = repo / "plugins" / "anime_derived.json"
    identity: dict[str, tuple[str, str]] = {}
    try:
        for record in derived.load(document).values():
            identity[record.folder.casefold()] = ("tv", str(record.tmdb))
        for folder, record in films.load(document).items():
            identity[folder.casefold()] = ("movie", str(record.tmdb))
    except (derived.DerivedError, films.FilmsError) as exc:
        print(f"warning: {exc}; falling back to a TMDB name search", file=sys.stderr)
    return identity


def _art_targets(
    settings,
    client: HttpJellyfinClient,
    libraries: Iterable[str],
    *,
    skip: Iterable[str] = (),
) -> list[posters.Target]:
    """Every title, season and episode Jellyfin holds in the clone libraries."""
    identity = _art_identity(settings.repo_root)
    wanted = set(skip)
    found: list[posters.Target] = []
    for library in libraries:
        library_id = settings.jellyfin_lib_ids.get(library, "").strip()
        if not library_id:
            continue
        items = client.library_items(library_id, kinds="Series,Movie,Season,Episode")
        root = settings.library_path(library)
        if "titles" not in wanted:
            found.extend(posters.titles(library, items, root, identity))
        if "seasons" not in wanted:
            found.extend(posters.seasons(library, items, root, identity))
        if "episodes" not in wanted:
            found.extend(posters.episodes(library, items, root))
    return found


def _art_mirrors(settings, client: HttpJellyfinClient) -> tuple[Path, ...]:
    """The configured mirrors, then the server's own live metadata tree.

    The last root is what closes the residual case: an image the server already
    fetched for an item - a landscape no snapshot holds, an episode's poster -
    lives there and nowhere else, so the item would keep the row as server state
    and lose the picture at the next rebuild. Reading it is the same contract a
    shadow copy gets (exact bytes, keyed by item id); being live rather than a
    snapshot, it also covers items the shadow copies predate.
    """
    roots = list(settings.art_mirrors)
    stated = client.internal_metadata_path()
    if stated is not None and (stated / "library").is_dir():
        roots.append(stated / "library")
    return tuple(roots)


def _art_apply(
    settings,
    targets: list[posters.Target],
    *,
    mirrors: tuple[Path, ...],
    refresh: bool,
    dry_run: bool,
    frames: bool | None = None,
    on_outcome: Callable[[posters.Outcome], None] | None = None,
) -> list[posters.Outcome]:
    api_key = anime_map.tmdb_api_key(settings.repo_root)
    offline = anime_map.is_offline(settings.repo_root)
    usable = api_key and not offline
    wanted = settings.art_frames if frames is None else frames
    return posters.apply(
        targets,
        fetch_json=posters.tmdb_client(api_key, settings.jellyfin_timeout_s) if usable else None,
        fetch_bytes=posters.fetch_image if usable else None,
        fetch_file=posters.mirror_reader(mirrors),
        grab_frame=(
            thumbs.grabber(ffmpeg=settings.ffmpeg, ffprobe=settings.ffprobe)
            if wanted
            else None
        ),
        refresh=refresh,
        dry_run=dry_run,
        art=posters.TITLE_ART,
        on_outcome=on_outcome,
    )


def _art_now(
    settings,
    store,
    logger,
    *,
    libraries: Iterable[str] | None = None,
    only: str | None = None,
) -> list[posters.Outcome]:
    """Give the clone its art after a sync has finished writing the tree.

    Only the libraries this run actually touched are walked - a sync that wrote
    nothing asks for nothing - so a new title reaches the library with its covers
    in the same pass, while an idle sync costs no extra request. Each file is
    kept by name, so even then the cost is one ``stat`` per file. Never raises: a
    missing key or an unreachable server must not fail a sync.
    """
    if not settings.art_enabled:
        return []
    if not settings.jellyfin_api_key:
        logger.info("art: skipped, MF_JELLYFIN_API_KEY is empty")
        return []
    allowed = set(libraries) if libraries is not None else set(LIBRARIES)
    wanted = [
        lib
        for lib in LIBRARIES
        if lib in allowed and settings.jellyfin_lib_ids.get(lib, "").strip()
    ]
    if not wanted:
        return []
    client = HttpJellyfinClient(
        settings.jellyfin_url, settings.jellyfin_api_key, settings.jellyfin_timeout_s
    )
    try:
        targets = _art_targets(settings, client, wanted)
    except JellyfinError as exc:
        logger.warning("art: cannot read the item list: %s", exc)
        return []
    if only:
        needle = str(only).casefold()
        targets = [
            target
            for target in targets
            if needle in target.name.casefold() or needle in target.folder.name.casefold()
        ]
    if not targets:
        return []
    outcomes = _art_apply(
        settings, targets, mirrors=_art_mirrors(settings, client), refresh=False, dry_run=False
    )
    missing = sum(
        1 for outcome in outcomes if outcome.status in (posters.NO_ART, posters.NO_MATCH)
    )
    frames = sum(
        sum(1 for _name, source in outcome.files if source == posters.FRAME)
        for outcome in outcomes
    )
    if frames:
        logger.info("art: %d thumbnail(s) taken from the episode itself", frames)
    if missing:
        logger.info("art: %d target(s) have no image to give them", missing)
    return outcomes


def _progress(args: argparse.Namespace, total: int) -> Callable[[posters.Outcome], None]:
    """One flushed line per target, so a long backfill is watchable in a log.

    A ``--json`` run keeps stdout for the payload and writes the progress to
    stderr, and the counter makes it obvious how far a long pass has got.
    """
    stream = sys.stderr if getattr(args, "json", False) else sys.stdout
    seen = 0

    def note(outcome: posters.Outcome) -> None:
        nonlocal seen
        seen += 1
        target = outcome.target
        where = target.folder.name
        if target.season is not None or target.stem:
            where = f"{target.folder.parent.name}/{target.folder.name}"
        if target.stem:
            where = f"{where}/{target.stem}"
        print(
            f"[{seen}/{total}] {outcome.status:<12} {target.library}/{where}  {outcome.detail}",
            file=stream,
            flush=True,
        )

    return note


def _cmd_posters(args: argparse.Namespace) -> int:
    """Write the image files Jellyfin reads from the clone, for every item it holds.

    The target list is the server's own item list, not a guess: every Series and
    Movie tile, every Season folder and every episode file under the libraries
    named. Each file is looked for in a mirror first - a copy of Jellyfin's own
    ``metadata/library`` tree, which is where the bytes it used to serve live -
    and only what the mirror does not hold is asked of TMDB. An episode no still
    exists for is given a frame of its own video, unless ``--no-frames`` says
    otherwise. A folder that already holds a file is ``kept``: only ``--refresh``
    rewrites one, and a frame thumb is re-asked for a still on every run.
    """
    settings = _load(args)
    if not settings.jellyfin_api_key:
        print(
            "MF_JELLYFIN_API_KEY is empty: the item list is read from Jellyfin",
            file=sys.stderr,
        )
        return EXIT_CONFIG
    client = HttpJellyfinClient(
        settings.jellyfin_url, settings.jellyfin_api_key, settings.jellyfin_timeout_s
    )

    if args.library and args.library not in settings.library_dirs:
        print(
            f"unknown library {args.library!r}: want one of {', '.join(LIBRARIES)}",
            file=sys.stderr,
        )
        return EXIT_CONFIG
    wanted = [args.library] if args.library else list(LIBRARIES)
    wired = [lib for lib in wanted if settings.jellyfin_lib_ids.get(lib, "").strip()]
    for library in wanted:
        if library not in wired:
            print(
                f"warning: MF_JELLYFIN_LIB_{library.upper()} is empty, skipping {library}",
                file=sys.stderr,
            )
    try:
        targets = _art_targets(settings, client, wired, skip=args.skip)
    except JellyfinError as exc:
        print(f"cannot read the item list: {exc}", file=sys.stderr)
        return EXIT_UNREACHABLE

    if args.only:
        needle = str(args.only).casefold()
        targets = [
            target
            for target in targets
            if needle in target.name.casefold() or needle in target.folder.name.casefold()
        ]

    if not targets:
        _emit(
            args,
            {"targets": 0, "outcomes": [], "ok": True},
            ["posters      nothing to do: no title, season or episode is wired"],
        )
        return EXIT_OK

    if not anime_map.tmdb_api_key(settings.repo_root):
        print(
            "warning: MF_TMDB_API_KEY is empty: only the mirror can answer",
            file=sys.stderr,
        )

    mirrors = tuple(Path(path) for path in args.mirror) + _art_mirrors(settings, client)
    outcomes = _art_apply(
        settings,
        targets,
        mirrors=mirrors,
        refresh=args.refresh,
        dry_run=args.dry_run,
        frames=not args.no_frames,
        on_outcome=_progress(args, len(targets)) if args.progress else None,
    )
    order = (
        posters.WROTE,
        posters.WOULD_WRITE,
        posters.KEPT,
        posters.NO_MATCH,
        posters.NO_ART,
        posters.FAILED,
    )
    counts = Counter(outcome.status for outcome in outcomes)
    sources = Counter(source for outcome in outcomes for _name, source in outcome.files)
    summary = "posters      " + ", ".join(
        f"{counts[status]} {status}" for status in order if counts[status]
    )
    if sources:
        detail = ", ".join(f"{count} from {source}" for source, count in sources.items())
        summary += f"  ({detail})"
    if args.dry_run:
        summary += "  (dry run: nothing written)"
    lines: list[str] = []
    for outcome in outcomes:
        target = outcome.target
        where = target.folder.name
        if target.season is not None or target.stem:
            where = f"{target.folder.parent.name}/{target.folder.name}"
        if target.stem:
            where = f"{where}/{target.stem}"
        lines.append(f"poster  {outcome.status:<12} {target.library}/{where}  {outcome.detail}")
    bad = (posters.NO_MATCH, posters.NO_ART, posters.FAILED)
    _emit(
        args,
        {
            "targets": len(targets),
            "sources": dict(sources),
            "outcomes": [
                {
                    "library": outcome.target.library,
                    "name": outcome.target.name,
                    "folder": str(outcome.target.folder),
                    "status": outcome.status,
                    "detail": outcome.detail,
                    "files": [{"name": name, "source": source} for name, source in outcome.files],
                }
                for outcome in outcomes
            ],
            "ok": not any(outcome.status in bad for outcome in outcomes),
        },
        [*lines, "", summary],
    )
    return EXIT_PROBLEMS if any(outcome.status in bad for outcome in outcomes) else EXIT_OK



# ── parser ───────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mediaforge",
        description="Maintain a Jellyfin-shaped clone tree beside a media library.",
    )
    parser.add_argument("--version", action="version", version=f"media-forge {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(sp: argparse.ArgumentParser, *, sources: bool = True) -> None:
        sp.add_argument(
            "--root",
            help="checkout whose .env to read (default: the installed checkout)",
        )
        sp.add_argument("--json", action="store_true", help="machine-readable output")
        if sources:
            sp.add_argument(
                "--source",
                action="append",
                metavar="ROOT_ID",
                help="limit to one source root (repeatable)",
            )

    init = sub.add_parser("init", help="create the clone tree, state dir and .env")
    common(init, sources=False)
    init.set_defaults(func=_cmd_init)

    plan = sub.add_parser("plan", help="print the full diff and write nothing")
    common(plan)
    plan.add_argument("--limit", type=int, default=40, help=argparse.SUPPRESS)
    plan.add_argument(
        "--only",
        default=None,
        metavar="TITLE",
        help="consider one source folder only; nothing outside it is planned or pruned",
    )
    plan.set_defaults(func=_cmd_plan)

    sync = sub.add_parser("sync", help="reconcile once")
    common(sync)
    sync.add_argument("--dry-run", action="store_true", help="force a dry run")
    sync.add_argument("--apply", action="store_true", help="force writes, overriding MF_DRY_RUN")
    sync.add_argument("--limit", type=int, default=40, help="ops to list in a dry run")
    sync.add_argument(
        "--full",
        action="store_true",
        help="also run the clone-tree sweep when its schedule says it is due",
    )
    sync.add_argument("--trigger", default="manual", help=argparse.SUPPRESS)
    sync.add_argument(
        "--only",
        default=None,
        metavar="TITLE",
        help="write inside one source folder only; nothing outside it is planned or pruned",
    )
    sync.set_defaults(func=_cmd_sync)

    drift_cmd = sub.add_parser(
        "drift", help="print which roots changed since the database last recorded them"
    )
    common(drift_cmd, sources=False)
    drift_cmd.set_defaults(func=_cmd_drift)

    sweep = sub.add_parser("sweep", help="remove dangling entries once")
    common(sweep)
    sweep.add_argument("--dry-run", action="store_true", help="force a dry run")
    sweep.add_argument("--apply", action="store_true", help="force writes, overriding MF_DRY_RUN")
    sweep.add_argument(
        "--grace",
        type=float,
        default=None,
        help="seconds a source must stay missing (default: MF_LIVENESS_GRACE_SECONDS)",
    )
    sweep.add_argument(
        "--tree-due",
        action="store_true",
        help="walk the clone tree only when its own schedule says it is due "
        "(a bare `sweep` walks it now)",
    )
    sweep.set_defaults(func=_cmd_sweep)

    daemon = sub.add_parser(
        "daemon", help="run sync/sweep on a clock, from filesystem events"
    )
    common(daemon)
    daemon.add_argument("--dry-run", action="store_true", help="force a dry run")
    daemon.add_argument(
        "--apply", action="store_true", help="force writes, overriding MF_DRY_RUN"
    )
    daemon.set_defaults(func=_cmd_daemon)

    watch = sub.add_parser(
        "watch", help="the old name for 'daemon'; kept so a deployed task keeps working"
    )
    common(watch)
    watch.add_argument("--dry-run", action="store_true", help="force a dry run")
    watch.add_argument("--apply", action="store_true", help="force writes, overriding MF_DRY_RUN")
    watch.set_defaults(func=_cmd_daemon)

    status = sub.add_parser("status", help="state, libraries and the last runs")
    common(status, sources=False)
    status.set_defaults(func=_cmd_status)

    check = sub.add_parser("verify", help="prove the clone tree matches the database")
    common(check, sources=False)
    check.add_argument("--no-orphans", action="store_true", help="skip the clone-tree walk")
    check.add_argument("--limit", type=int, default=20, help="rows shown per problem class")
    check.set_defaults(func=_cmd_verify)

    plugins = sub.add_parser("plugins", help="list plugins and the score for each root")
    common(plugins, sources=False)
    plugins.set_defaults(func=_cmd_plugins)

    jellyfin = sub.add_parser("jellyfin-check", help="print the .env library ids")
    common(jellyfin, sources=False)
    jellyfin.add_argument(
        "--no-ghosts",
        action="store_true",
        help="skip the item walk that reports paths Jellyfin lists but cannot resolve",
    )
    jellyfin.add_argument(
        "--limit", type=int, default=40, help="ghost rows shown before the count"
    )
    jellyfin.set_defaults(func=_cmd_jellyfin_check)

    seasons = sub.add_parser(
        "anime-seasons",
        help="regenerate plugins/anime_seasons.json from the TMDB fixture",
    )
    common(seasons, sources=False)
    seasons.add_argument(
        "--refresh",
        action="store_true",
        help="re-fetch the fixture from TMDB first (needs MF_TMDB_API_KEY)",
    )
    seasons.add_argument(
        "--date",
        default=None,
        help="fetched date for a refresh (default: today); YYYY-MM-DD",
    )
    seasons.add_argument("--fixture", default=None, help="fixture path to read/write")
    seasons.add_argument("--map", default=None, help="map path to write")
    seasons.set_defaults(func=_cmd_anime_seasons)

    layout = sub.add_parser(
        "anime-layout",
        help="derive plugins/anime_derived.json from MAL identity and TMDB seasons",
    )
    common(layout, sources=False)
    layout.add_argument(
        "--source",
        default=None,
        help="anime source root (default: the source root named animeunity)",
    )
    layout.add_argument(
        "--library",
        default=None,
        help="the downloader's cache/library.json (default: MF_ANIME_LIBRARY)",
    )
    layout.add_argument(
        "--out", default=None, help="layout file to write (default: plugins/anime_derived.json)"
    )
    layout.add_argument("--report", default=None, help="markdown report path to write")
    layout.add_argument(
        "--expectations",
        default=None,
        help="the reviewed refusal list (default: plugins/anime_refusals.json)",
    )
    layout.add_argument(
        "--cache", default=None, help="cache directory (default: state/cache in the repo)"
    )
    layout.add_argument(
        "--refresh",
        action="store_true",
        help="re-fetch every cached answer from Jikan, TMDB and the anime pages",
    )
    layout.add_argument(
        "--offline",
        action="store_true",
        help="answer from the cache only, never touch the network",
    )
    layout.add_argument(
        "--check",
        action="store_true",
        help=(
            "write nothing; exit 1 when the layout on disk is not what this run "
            "derives, or when a refusal is not in the reviewed list"
        ),
    )
    layout.add_argument(
        "--date",
        default=None,
        help="generated date to record (default: today); YYYY-MM-DD",
    )
    layout.add_argument(
        "--snapshot",
        default=None,
        help="AniBridge mappings.json (default: <cache>/anibridge/mappings.json)",
    )
    layout.add_argument(
        "--specials",
        default=None,
        help="measured TheTVDB specials snapshot (default: plugins/anime_specials.json)",
    )
    layout.add_argument(
        "--allow-unpinned",
        action="store_true",
        help="accept a snapshot whose sha256 is not the pinned one",
    )
    layout.set_defaults(func=_cmd_anime_layout)

    posters_cmd = sub.add_parser(
        "posters",
        help="write the art Jellyfin reads from the clone: poster, backdrop, logo, thumbs",
    )
    common(posters_cmd, sources=False)
    posters_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="resolve and name what it would write, write nothing",
    )
    posters_cmd.add_argument(
        "--refresh", action="store_true", help="rewrite a file that is already there"
    )
    posters_cmd.add_argument(
        "--library",
        default=None,
        metavar="NAME",
        help="only one library (default: every one with an id)",
    )
    posters_cmd.add_argument(
        "--only",
        default=None,
        metavar="TITLE",
        help="only targets whose name or folder contains this text",
    )
    posters_cmd.add_argument(
        "--skip",
        action="append",
        default=[],
        choices=("titles", "seasons", "episodes"),
        help="leave one kind of target alone (repeatable)",
    )
    posters_cmd.add_argument(
        "--mirror",
        action="append",
        default=[],
        metavar="DIR",
        help="a copy of Jellyfin's metadata/library to restore from (repeatable)",
    )
    posters_cmd.add_argument(
        "--no-frames",
        action="store_true",
        help="leave an episode no still exists for blank instead of taking one frame of it",
    )
    posters_cmd.add_argument(
        "--progress",
        action="store_true",
        help="print one flushed line per target as it is reached, for a long backfill",
    )
    posters_cmd.set_defaults(func=_cmd_posters)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ConfigError as exc:
        print(f"config: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except JellyfinError as exc:
        print(f"jellyfin: {exc}", file=sys.stderr)
        return EXIT_UNREACHABLE
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return EXIT_PROBLEMS


if __name__ == "__main__":
    raise SystemExit(main())

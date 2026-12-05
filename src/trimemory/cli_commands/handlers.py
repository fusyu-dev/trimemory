from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from typing import Any

from ..config import load_config, resolve_memory_home
from .bridges import (
    _prune_stale_sessions_fallback,
    _purge_legacy_noise_fallback,
    _run_consolidate_bridge,
    _run_eval_bridge,
)
from .formatters import (
    _accepts_kwarg,
    _compute_sync_budgets,
    _format_record_view_bridge,
    _open_engine,
    _read_last_runs,
    _rotate_log_file,
    _search_hit_card,
    _session_key,
)


def _handle_remember(args: argparse.Namespace, home: Path) -> Any:
    from ..pipelines import run_remember

    return run_remember(
        instruction=args.instruction,
        workspace=args.workspace,
        source_agent=args.agent,
        category=args.category,
        memory_home=home,
    )


def _handle_scan(args: argparse.Namespace, home: Path) -> Any:
    from ..pipelines import run_scan

    return run_scan(memory_home=home, agent_filter=args.agent, max_items=args.max_items)


def _handle_consolidate(args: argparse.Namespace, home: Path) -> Any:
    return _run_consolidate_bridge(
        home,
        if_dirty=args.if_dirty,
        allow_shrink=args.allow_shrink,
        dry_run=args.dry_run,
        compact_group=args.compact_group or None,
        max_batches=args.max_batches,
    )


def _handle_promote(args: argparse.Namespace, home: Path) -> Any:
    from ..pipelines import run_promote_to_runbook

    return run_promote_to_runbook(
        args.record_ids,
        slug=args.slug,
        title=args.title,
        supersede_sources=args.supersede_sources,
        dry_run=args.dry_run,
        memory_home=home,
    )


def _handle_eval(args: argparse.Namespace, home: Path) -> Any:
    return _run_eval_bridge(
        home,
        backup_stamp=args.backup_stamp,
        sample_limit=args.sample_limit,
        mode=args.mode,
        queries_file=args.queries,
        top_k=args.top_k,
        compare_model=args.compare_model,
        compare_effort=args.compare_effort,
    )


def _handle_mcp(args: argparse.Namespace, home: Path) -> None:
    from ..mcp_server import serve_mcp_stdio

    serve_mcp_stdio(
        memory_home=home,
        read_only=args.read_only,
        source_agent=args.source_agent,
        default_view=args.default_view,
    )
    return None


def _stop_detached_ui(home: Path, resolved_home: str) -> dict[str, Any]:
    pid_file = home / "sync" / "ui.pid"
    if not pid_file.is_file():
        return {"status": "not_running"}
    try:
        info = json.loads(pid_file.read_text(encoding="utf-8"))
        pid = int(info.get("pid", 0))
        recorded_home = str(info.get("home") or "")
    except (OSError, ValueError, TypeError):
        pid_file.unlink(missing_ok=True)
        return {"status": "not_running"}
    if recorded_home and Path(recorded_home).resolve() != Path(resolved_home):
        return {"status": "not_running"}
    cmdline = subprocess.run(
        ["ps", "-p", str(pid), "-o", "command="],
        capture_output=True,
        text=True,
    ).stdout.strip()
    expected_homes = {str(home), resolved_home}
    home_matches = any(
        re.search(r"(?:^|\s)--home[ =]" + re.escape(cand_h) + r"(?:\s|$)", cmdline)
        for cand_h in expected_homes
        if cand_h
    )
    is_expected_ui = (
        pid > 0
        and bool(re.search(r"(?:^|\s)trimemory\.cli(?:\s|$)", cmdline))
        and bool(re.search(r"(?:^|\s)ui(?:\s|$)", cmdline))
        and home_matches
    )
    if not is_expected_ui:
        pid_file.unlink(missing_ok=True)
        return {"status": "not_running"}
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    exited = False
    for _ in range(50):
        if subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode != 0:
            exited = True
            break
        time.sleep(0.1)
    if not exited:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            exited = True
        if not exited:
            for _ in range(10):
                if subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode != 0:
                    exited = True
                    break
                time.sleep(0.1)
    if not exited:
        return {"status": "stop_timeout", "pid": pid}
    pid_file.unlink(missing_ok=True)
    return {"status": "stopped", "pid": pid}


def _start_detached_ui(args: argparse.Namespace, home: Path, resolved_home: str) -> dict[str, Any]:
    import webbrowser
    from ..ui import probe_running_ui

    pid_file = home / "sync" / "ui.pid"
    port = args.port or 18930
    url = f"http://127.0.0.1:{port}/"
    if probe_running_ui(port, home):
        if not args.no_open:
            webbrowser.open(url)
        return {"status": "already_running", "url": url, "port": port}
    log_dir = home / "sync" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    ui_log = log_dir / "ui.log"
    _rotate_log_file(ui_log)
    src_root = str(Path(__file__).resolve().parents[2])
    env = dict(os.environ)
    env["PYTHONPATH"] = src_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    spawner = (
        "import json, subprocess, sys\n"
        "log_path, py_exe, home_dir, port_str = sys.argv[1:5]\n"
        "with open(log_path, 'a', encoding='utf-8') as fh:\n"
        "    p = subprocess.Popen(\n"
        "        [py_exe, '-m', 'trimemory.cli', '--home', home_dir, 'ui', '--port', port_str, '--no-open'],\n"
        "        stdin=subprocess.DEVNULL, stdout=fh, stderr=fh, start_new_session=True,\n"
        "    )\n"
        "print(json.dumps({'pid': p.pid}))\n"
    )
    launched = subprocess.run(
        [
            sys.executable,
            "-W",
            "ignore::ResourceWarning",
            "-c",
            spawner,
            str(ui_log),
            sys.executable,
            resolved_home,
            str(port),
        ],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    daemon_pid = int(json.loads(launched.stdout.strip())["pid"])
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if probe_running_ui(port, home):
            pid_file.parent.mkdir(parents=True, exist_ok=True)
            pid_file.write_text(
                json.dumps({"pid": daemon_pid, "port": port, "home": resolved_home}) + "\n",
                encoding="utf-8",
            )
            if not args.no_open:
                webbrowser.open(url)
            return {"status": "started", "url": url, "port": port, "pid": daemon_pid}
        if subprocess.run(["ps", "-p", str(daemon_pid)], capture_output=True).returncode != 0:
            break
        time.sleep(0.1)
    try:
        os.kill(daemon_pid, signal.SIGTERM)
    except OSError:
        pass
    log_tail = ""
    try:
        log_tail = ui_log.read_text(encoding="utf-8", errors="replace").strip()[-600:]
    except OSError:
        pass
    detail = f" ({log_tail})" if log_tail else ""
    raise OSError(f"failed to start UI server on 127.0.0.1:{port}; check {ui_log}{detail}")


def _handle_ui(args: argparse.Namespace, home: Path) -> Any:
    from ..ui import serve_ui

    resolved_home = str(home.resolve())
    if args.stop:
        return _stop_detached_ui(home, resolved_home)
    if args.detach:
        return _start_detached_ui(args, home, resolved_home)
    serve_ui(memory_home=home, port=args.port, open_browser=not args.no_open)
    return None


def _handle_migrate(args: argparse.Namespace, home: Path) -> Any:
    from ..migration import migrate_from_codex

    return migrate_from_codex(
        source_home=args.source_home,
        target_home=home,
        legacy_state_path=args.legacy_state_path,
        force_rebuild=args.force_rebuild,
    )


def _handle_import(args: argparse.Namespace, home: Path) -> Any:
    from ..importers import detect_sources, execute_import, preview_import

    if args.detect:
        return detect_sources(memory_home=home, project_path=args.import_path or None)
    raw_text = args.import_text or ""
    if args.import_stdin:
        raw_text = sys.stdin.read()
    extra_tags = [x.strip() for x in (args.tags or "").split(",") if x.strip()]
    preview = preview_import(
        source=args.import_source,
        path=args.import_path or None,
        text=raw_text,
        split_mode=args.split_mode,
        default_category=args.category,
        default_workspace=args.workspace,
        default_applicability=args.applicability,
        extra_tags=extra_tags,
        memory_home=home,
    )
    if args.dry_run:
        return {"status": "dry_run", **preview}
    items = preview["items"]
    if args.force:
        for it in items:
            it["selected"] = True
    result = execute_import(
        items,
        memory_home=home,
        create_backup=not args.no_backup,
        force_unchanged=args.force,
        run_consolidate=args.consolidate,
    )
    result["preview_counts"] = preview["counts"]
    result["warnings"] = preview["warnings"]
    return result


def _handle_search(args: argparse.Namespace, home: Path) -> dict[str, Any]:
    engine = _open_engine(home, read_only=True)
    hits = engine.search(
        args.query,
        source_agent=args.agent,
        category=args.category,
        workspace=args.workspace,
        include_inactive=args.include_inactive,
        for_agent=args.for_agent,
        applicability=args.applicability,
        limit=args.limit,
    )
    if args.full:
        return {"memories": [r.to_dict() for r in hits]}
    return {"memories": [_search_hit_card(r, args.query) for r in hits]}


def _handle_status(args: argparse.Namespace, home: Path) -> dict[str, Any]:
    from ..providers import summarize_provider_telemetry
    from ..storage import StateManager

    engine = _open_engine(home, read_only=True)
    state = StateManager(memory_home=home)
    cfg = load_config(home)
    state_data = state.load()
    sessions = state.list_sessions()
    audit = engine.audit_hierarchy()
    return {
        "memory_home": str(home),
        "stats": engine.stats(),
        "health": {
            "healthy": audit["healthy"],
            "dangling_refs": (
                len(audit["dangling_l0_groups"])
                + len(audit["dangling_l0_files"])
                + len(audit["dangling_l1_refs"])
            ),
            "orphan_project_count": audit["orphan_project_count"],
            "attachable_orphan_count": audit["attachable_orphan_count"],
            "attachable_unscoped_count": int(audit.get("attachable_unscoped_count", 0)),
            "bloated_group_count": len(audit["bloated_groups"]),
            "hot_unpromoted_count": len(audit["hot_unpromoted"]),
            "hot_unpromoted_total": int(audit.get("hot_unpromoted_total", len(audit["hot_unpromoted"]))),
            "hot_unlinked_count": len(audit.get("hot_unlinked", [])),
            "near_duplicate_l0_count": len(audit.get("near_duplicate_l0_rules", [])),
            "unlinked_cold_l2_count": int(audit.get("unlinked_cold_l2_count", 0)),
            "stale_host_path_count": len(audit.get("stale_host_paths", [])),
        },
        "sync_budgets": _compute_sync_budgets(engine, home, cfg),
        "instruction_sync_pending": bool(state_data.get("instruction_sync_pending")),
        "last_runs": _read_last_runs(state, home),
        "telemetry": summarize_provider_telemetry(home),
        "sessions": len(sessions),
        "ignored_sessions": sum(bool(s.get("ignored")) for s in sessions),
    }


def _handle_show(args: argparse.Namespace, engine: Any) -> dict[str, Any]:
    record = engine.get_record(args.id_or_slug, bump_recall=False)
    if not record:
        raise ValueError("memory not found: " + args.id_or_slug)
    view_data = _format_record_view_bridge(
        engine,
        record,
        raw=args.raw,
        outline=args.outline,
        section=args.section,
        lines=args.lines,
        around=args.around,
        context_lines=args.context,
    )
    bumped = engine.get_record(record.id, bump_recall=True)
    if bumped is not None and isinstance(view_data, dict):
        view_data["recall_count"] = bumped.recall_count
        view_data["last_recalled_at"] = bumped.last_recalled_at
    return view_data


def _handle_sync_instructions(args: argparse.Namespace, home: Path, engine: Any, state: Any) -> dict[str, Any]:
    from ..sync_targets import sync_instruction_targets

    cfg = load_config(home)
    targets = cfg.instruction_targets if args.target == "all" else [args.target]
    with state.lock("consolidate", timeout=10.0):
        synced = sync_instruction_targets(
            l0_summary=engine.read_l0_summary(),
            l0_by_view=engine.read_l0_views(),
            targets=targets,
            memory_home=home,
            dry_run=args.dry_run,
            target_views=cfg.target_views,
        )
        if args.target == "all" and not args.dry_run:
            state.record_instruction_sync(synced)
        return {"synced_targets": synced}


def _handle_note(args: argparse.Namespace, engine: Any, state: Any) -> dict[str, Any]:
    from ..storage.record_edit import edit_record

    record = edit_record({
        "title": args.title,
        "body": args.body,
        "category": args.category,
        "workspace": args.workspace,
        "tags": [x.strip() for x in args.tags.split(",") if x.strip()],
    })
    with state.lock("consolidate", timeout=10.0):
        return {"record": engine.upsert_record(record, mark_consolidated=False).to_dict()}


def _handle_ignore(args: argparse.Namespace, engine: Any, state: Any) -> dict[str, Any]:
    ignored = args.command == "ignore"
    with state.lock("state"):
        key = _session_key(state, args.session, args.agent)
        session = state.set_ignored(
            key,
            ignored=ignored,
            reason="cli",
            source_agent=args.agent,
            _state_locked=True,
        )
    result: dict[str, Any] = {"session": session}
    from ..pipelines.async_pipeline import purge_session_dirty

    try:
        with state.lock("consolidate", timeout=1.5):
            purge_session_dirty(state, engine, key)
        result["purge_deferred"] = False
    except (TimeoutError, BlockingIOError):
        result["purge_deferred"] = True
    return result


def _handle_audit(args: argparse.Namespace, home: Path) -> dict[str, Any]:
    from ..storage import StateManager

    if not (args.fix or args.purge_noise or args.prune_state or args.archive_cold):
        engine = _open_engine(home, read_only=True)
        return engine.audit_hierarchy()

    engine, state = _open_engine(home, read_only=False), StateManager(memory_home=home)
    out: dict[str, Any] = {}
    if args.fix:
        with state.lock("consolidate", timeout=15.0):
            if args.dry_run:
                preview = engine.audit_hierarchy()
                out["repair"] = {
                    "dry_run": True,
                    "changed": False,
                    "would_remove_or_repoint": len(preview.get("dangling_l1_refs", [])),
                    "would_attach": (
                        int(preview.get("attachable_orphan_count", 0))
                        + (int(preview.get("attachable_unscoped_count", 0)) if args.include_unscoped else 0)
                    ),
                }
            elif _accepts_kwarg(engine.repair_hierarchy_links, "include_unscoped"):
                out["repair"] = engine.repair_hierarchy_links(include_unscoped=args.include_unscoped)
            else:
                out["repair"] = engine.repair_hierarchy_links()
    if args.purge_noise:
        with state.lock("consolidate", timeout=15.0):
            purge_fn = getattr(engine, "purge_legacy_noise_and_calibrate", None)
            if callable(purge_fn):
                out["purge_noise"] = purge_fn(
                    dry_run=args.dry_run,
                    materialize_linked_sqlite=args.materialize_linked,
                )
            else:
                out["purge_noise"] = _purge_legacy_noise_fallback(
                    engine,
                    dry_run=args.dry_run,
                    materialize_linked_sqlite=args.materialize_linked,
                )
    if args.prune_state:
        prune_fn = getattr(state, "prune_stale_sessions", None)
        if callable(prune_fn):
            out["prune_state"] = prune_fn(
                missing_max_age_days=args.missing_max_age_days,
                dry_run=args.dry_run,
            )
        else:
            out["prune_state"] = _prune_stale_sessions_fallback(
                state,
                missing_max_age_days=args.missing_max_age_days,
                dry_run=args.dry_run,
            )
    if args.archive_cold:
        with state.lock("consolidate", timeout=15.0):
            out["archive_cold"] = engine.archive_cold_records(
                min_age_days=args.cold_days,
                only_unlinked=not args.include_linked_cold,
                dry_run=args.dry_run,
            )
    out["audit"] = engine.audit_hierarchy()
    return out


_STATELESS_HANDLERS = {
    "remember": _handle_remember,
    "scan": _handle_scan,
    "consolidate": _handle_consolidate,
    "promote": _handle_promote,
    "eval": _handle_eval,
    "mcp": _handle_mcp,
    "ui": _handle_ui,
    "migrate": _handle_migrate,
    "import": _handle_import,
    "search": _handle_search,
    "status": _handle_status,
    "audit": _handle_audit,
}


def execute_command(args: argparse.Namespace) -> Any:
    home = resolve_memory_home(args.home)
    handler = _STATELESS_HANDLERS.get(args.command)
    if handler is not None:
        return handler(args, home)

    from ..storage import StateManager

    engine, state = _open_engine(home, read_only=False), StateManager(memory_home=home)
    if args.command == "backup":
        return engine.create_backup(args.dest)
    if args.command == "restore":
        return engine.restore_backup(args.source)
    if args.command == "sync-instructions":
        return _handle_sync_instructions(args, home, engine, state)
    if args.command == "reindex":
        with state.lock("consolidate", timeout=10.0):
            return engine.reindex_from_markdown()
    if args.command == "note":
        return _handle_note(args, engine, state)
    if args.command in ("ignore", "unignore"):
        return _handle_ignore(args, engine, state)
    if args.command == "show":
        return _handle_show(args, engine)
    raise ValueError("unknown command")

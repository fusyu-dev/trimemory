from __future__ import annotations

from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
from pathlib import Path
import socketserver
import threading
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
import webbrowser

from ..config import (
    ScheduleConfig,
    load_config,
    normalize_language,
    resolve_memory_home,
    save_config,
)
from ..launchd_ctl import apply_launchd_schedule, inspect_launchd_schedule
from ..models import VALID_APPLICABILITIES
from ..pipelines.async_pipeline import sync_current_instructions
from ..sync_targets import infer_target_view
from .presenters import (
    _build_history_payload,
    _build_tree_payload,
    _compute_sync_budgets,
    _parse_l0_hierarchy,
    _read_last_runs,
)
from .providers_api import (
    _VALID_PROVIDER_TYPES,
    _detect_local_cli_bins,
    _mask_secret,
    _parse_provider_update,
    _probe_provider_config,
    _resolve_cli_binary,
    _serialize_presets,
    _serialize_provider,
)
from .record_ops import (
    _attach_record_bridge,
    _content_version,
    _disk_source_sha256,
    _edit_record,
    _record_json,
    _require_managed_record,
    _rules_json,
)

__all__ = [
    "STATIC_DIR",
    "STATIC_CSS_FILES",
    "STATIC_JS_FILES",
    "STATIC_ROUTES",
    "HTML",
    "create_ui_server",
    "probe_running_ui",
    "serve_ui",
    "_edit_record",
    "_content_version",
    "_parse_l0_hierarchy",
    "_build_tree_payload",
    "_build_history_payload",
    "_attach_record_bridge",
    "_compute_sync_budgets",
    "_read_last_runs",
    "_mask_secret",
    "_resolve_cli_binary",
    "_parse_provider_update",
    "_probe_provider_config",
]


STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_CSS_FILES: tuple[str, ...] = (
    "css/tokens.css",
    "css/layout.css",
    "css/explorer_rules.css",
    "css/privacy_audit.css",
    "css/importer_providers.css",
    "styles.css",
)
STATIC_JS_FILES: tuple[str, ...] = (
    "i18n.js",
    "js/core.js",
    "js/drawers.js",
    "js/explorer.js",
    "js/memories.js",
    "js/rules.js",
    "js/privacy.js",
    "js/audit.js",
    "js/importer.js",
    "js/providers.js",
    "app.js",
)
STATIC_ROUTES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    **{
        f"/static/{rel}": (rel, "text/css; charset=utf-8")
        for rel in STATIC_CSS_FILES
    },
    **{
        f"/static/{rel}": (rel, "application/javascript; charset=utf-8")
        for rel in STATIC_JS_FILES
    },
}

_ACTION_NAMES = (
    "scan",
    "consolidate",
    "consolidate-preview",
    "compact-group",
    "sync-instructions",
    "reindex",
    "audit-fix",
    "audit-purge",
    "promote-runbook",
    "eval-search",
)
_PARAMETERIZED_ACTIONS = frozenset(
    {"compact-group", "audit-fix", "audit-purge", "promote-runbook", "eval-search"}
)
_VALID_DEDUPE_VIEWS: dict[str, list[str]] = {
    "shared": ["shared"],
    "agy_only": ["agy_only"],
    "codex_only": ["codex_only"],
    "mixed_agy": ["agy_only", "shared"],
    "mixed_codex": ["codex_only", "shared"],
    "agy": ["agy_only", "shared"],
    "codex": ["codex_only", "shared"],
}


def _read_static_text(filename: str) -> str:
    return (STATIC_DIR / filename).read_text(encoding="utf-8")


HTML = _read_static_text("index.html")


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


class _ActionTracker:
    """Thread-safe coordinator and deduplicator for long-running UI actions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[str, dict[str, Any]] = {
            name: {
                "action": name,
                "running": False,
                "run_id": 0,
                "started_at": None,
                "finished_at": None,
                "status": "idle",
                "result": None,
                "error": None,
            }
            for name in _ACTION_NAMES
        }
        self._events: dict[str, threading.Event] = {}
        self._seq = 0

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {name: dict(info) for name, info in self._states.items()}

    def acquire(self, action: str) -> tuple[str, dict[str, Any] | None, threading.Event | None]:
        """Claim an action run or attach as a waiter. Returns (mode, run_state, event)."""
        with self._lock:
            cur = self._states[action]
            if cur["running"]:
                if action in _PARAMETERIZED_ACTIONS:
                    return "conflict", None, None
                cur["waiters"] = int(cur.get("waiters") or 0) + 1
                return "wait", cur, self._events.get(action)
            self._seq += 1
            run_id = int(time.time() * 1000) * 1000 + (self._seq % 1000)
            ev = threading.Event()
            self._events[action] = ev
            run_state: dict[str, Any] = {
                "action": action,
                "running": True,
                "run_id": run_id,
                "started_at": time.time(),
                "finished_at": None,
                "status": "running",
                "result": None,
                "error": None,
                "waiters": 0,
            }
            self._states[action] = run_state
            return "owner", run_state, ev

    def read_state(self, run_state: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            return dict(run_state)

    def finish(
        self,
        run_state: dict[str, Any],
        ev: threading.Event | None,
        *,
        result: Any = None,
        error: str | None = None,
    ) -> None:
        with self._lock:
            run_state.update(
                running=False,
                finished_at=time.time(),
                status="error" if error is not None else "ok",
                result=None if error is not None else result,
                error=error,
            )
            if ev is not None:
                ev.set()


@dataclass
class _UIContext:
    home: Path
    cfg: Any
    explicit_config: Any
    engine: Any
    state: Any
    actions: _ActionTracker

    def active_cfg(self) -> Any:
        if self.explicit_config is None and (self.home / "config.json").is_file():
            return load_config(self.home)
        return self.cfg

    def live_cfg(self) -> Any:
        return load_config(self.home) if (self.home / "config.json").is_file() else self.cfg


def _execute_ui_action(ctx: _UIContext, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    cur_cfg = ctx.active_cfg()
    opts = payload or {}
    if action == "scan":
        from ..pipelines import run_scan
        return run_scan(memory_home=ctx.home, config=cur_cfg)
    if action == "consolidate":
        from ..pipelines import run_consolidate
        return run_consolidate(memory_home=ctx.home, config=cur_cfg)
    if action == "consolidate-preview":
        from ..pipelines import run_consolidate
        return run_consolidate(memory_home=ctx.home, config=cur_cfg, dry_run=True)
    if action == "compact-group":
        from ..pipelines import run_consolidate
        group_title = str(opts.get("group_title") or "").strip()
        if not group_title:
            raise ValueError("group_title is required")
        return run_consolidate(
            memory_home=ctx.home,
            config=cur_cfg,
            compact_group=group_title,
            dry_run=bool(opts.get("dry_run", True)),
        )
    if action == "sync-instructions":
        with ctx.state.lock("consolidate", timeout=10.0):
            return {
                "status": "ok",
                "synced_targets": sync_current_instructions(ctx.engine, ctx.state, cur_cfg),
            }
    if action == "reindex":
        with ctx.state.lock("consolidate", timeout=10.0):
            return ctx.engine.reindex_from_markdown()
    if action == "audit-fix":
        include_unscoped = bool(opts.get("include_unscoped", False))
        with ctx.state.lock("consolidate", timeout=15.0):
            if _accepts_kwarg(ctx.engine.repair_hierarchy_links, "include_unscoped"):
                repair = ctx.engine.repair_hierarchy_links(include_unscoped=include_unscoped)
            else:
                repair = ctx.engine.repair_hierarchy_links()
        return {"status": "ok", "repair": repair, "audit": ctx.engine.audit_hierarchy()}
    if action == "audit-purge":
        return _execute_audit_purge(ctx, opts)
    if action == "promote-runbook":
        return _execute_promote_runbook(ctx, cur_cfg, opts)
    if action == "eval-search":
        from ..eval_harness import run_search_eval
        top_k = max(1, min(20, int(opts.get("top_k", 5))))
        sample_limit = max(1, min(100, int(opts.get("sample_limit", 30))))
        return run_search_eval(memory_home=ctx.home, top_k=top_k, sample_limit=sample_limit)
    raise KeyError(action)


def _execute_audit_purge(ctx: _UIContext, opts: dict[str, Any]) -> dict[str, Any]:
    dry = bool(opts.get("dry_run", True))
    do_noise = bool(opts.get("purge_noise", True))
    do_mat = bool(opts.get("materialize_linked", False))
    do_prune = bool(opts.get("prune_state", True))
    do_cold = bool(opts.get("archive_cold", False))
    cold_days = max(1, int(opts.get("cold_days", 90)))
    only_unlinked = bool(opts.get("only_unlinked", True))
    missing_days = max(1, int(opts.get("missing_max_age_days", 30)))
    out: dict[str, Any] = {"status": "ok", "dry_run": dry}
    with ctx.state.lock("consolidate", timeout=15.0):
        if do_noise:
            out["purge_noise"] = ctx.engine.purge_legacy_noise_and_calibrate(
                dry_run=dry,
                materialize_linked_sqlite=do_mat,
            )
        if do_prune:
            out["prune_state"] = ctx.state.prune_stale_sessions(
                missing_max_age_days=missing_days,
                dry_run=dry,
            )
        if do_cold:
            out["archive_cold"] = ctx.engine.archive_cold_records(
                min_age_days=cold_days,
                only_unlinked=only_unlinked,
                dry_run=dry,
            )
    out["audit"] = ctx.engine.audit_hierarchy()
    return out


def _execute_promote_runbook(ctx: _UIContext, cur_cfg: Any, opts: dict[str, Any]) -> dict[str, Any]:
    from ..pipelines import run_promote_to_runbook

    raw_ids = opts.get("record_ids")
    if isinstance(raw_ids, str):
        rec_ids = [raw_ids]
    elif isinstance(raw_ids, list):
        rec_ids = [str(x) for x in raw_ids if str(x).strip()]
    else:
        rec_ids = []
    if not rec_ids:
        raise ValueError("record_ids must be a non-empty list")
    return run_promote_to_runbook(
        rec_ids,
        slug=str(opts.get("slug") or ""),
        title=str(opts.get("title") or ""),
        supersede_sources=bool(opts.get("supersede_sources", False)),
        dry_run=bool(opts.get("dry_run", True)),
        memory_home=ctx.home,
        config=cur_cfg,
    )


class _LocalThreadingHTTPServer(ThreadingHTTPServer):
    """Avoid blocking reverse DNS (socket.getfqdn) on loopback binds."""

    ctx: _UIContext

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class _UIRequestHandler(BaseHTTPRequestHandler):
    server: _LocalThreadingHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        return

    @property
    def _ctx(self) -> _UIContext:
        return self.server.ctx

    def _reply(self, code: int, data: Any, html: bool = False, content_type: str | None = None) -> None:
        if content_type is None:
            content_type = "text/html; charset=utf-8" if html else "application/json; charset=utf-8"
        is_text_payload = html or content_type != "application/json; charset=utf-8"
        body = data.encode("utf-8") if is_text_payload else json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; script-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _allowed(self) -> bool:
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        return host in hosts and (not origin or origin in {f"http://{host}"})

    def _body(self, max_bytes: int = 1_000_000) -> dict[str, Any]:
        size = int(self.headers.get("Content-Length", "0"))
        if size < 0 or size > max_bytes:
            raise ValueError("request body too large")
        if not size:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise ValueError("expected application/json")
        data = json.loads(self.rfile.read(size).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data

    # --- GET handlers ---

    def _handle_get_stats(self) -> None:
        from ..providers import summarize_provider_telemetry

        ctx = self._ctx
        cur_cfg = ctx.active_cfg()
        tv = getattr(cur_cfg, "target_views", None) or {}
        state_data = ctx.state.load()
        self._reply(200, {
            "stats": ctx.engine.stats(),
            "memory_home": str(ctx.home),
            "instruction_targets": list(cur_cfg.instruction_targets),
            "instruction_target_details": [
                {"target": str(t), "view": infer_target_view(t, tv)} for t in cur_cfg.instruction_targets
            ],
            "sync_budgets": _compute_sync_budgets(ctx.engine, ctx.home, cur_cfg),
            "instruction_sync_pending": bool(state_data.get("instruction_sync_pending")),
            "instruction_sync_failures": list(state_data.get("instruction_sync_failures") or []),
            "last_runs": _read_last_runs(ctx.state, ctx.home),
            "telemetry": summarize_provider_telemetry(ctx.home),
            "actions": ctx.actions.snapshot(),
        })

    def _handle_get_memories(self, query: str) -> None:
        ctx = self._ctx
        q = parse_qs(query, keep_blank_values=True)
        value = lambda name, default="": q.get(name, [default])[0]
        status = value("status", "active")
        if status not in ("active", "archived", "all"):
            raise ValueError("invalid status")
        applicability = value("applicability")
        if applicability and applicability not in VALID_APPLICABILITIES:
            raise ValueError("invalid applicability")
        cold_only = value("cold_only") in ("1", "true")
        filters = dict(
            source_agent=value("source_agent"),
            category=value("category"),
            workspace=value("workspace"),
            for_agent=value("for_agent"),
            applicability=applicability,
        )
        if value("q"):
            limit = 100
            if status == "archived" or filters["workspace"] or cold_only:
                stats = ctx.engine.stats()
                limit = max(limit, stats.get("active_count", 0) + stats.get("archived_count", 0))
            records = ctx.engine.search(value("q"), include_inactive=status != "active", limit=limit, **filters)
            if filters["workspace"]:
                records = [r for r in records if r.workspace == filters["workspace"]]
            if status == "archived":
                records = [r for r in records if not r.is_active or r.clean_status != "active"]
        else:
            fetch_limit = 10000 if cold_only else 100
            records = ctx.engine.list_records(status=status, limit=fetch_limit, **filters)
        if cold_only:
            cold_cutoff = int(time.time()) - 30 * 86400
            records = [
                r for r in records
                if r.is_active == 1
                and r.clean_status == "active"
                and r.category in ("rollout", "troubleshooting", "note", "runbook")
                and r.recall_count == 0
                and 0 < r.created_at < cold_cutoff
            ]
        records = records[:200 if cold_only else 100]
        self._reply(200, {"memories": [_record_json(r, ctx.home) for r in records]})

    def _handle_get_rules(self, query: str) -> None:
        q = parse_qs(query, keep_blank_values=True)
        req_view = q.get("view", ["default"])[0] or "default"
        rules_payload = _rules_json(self._ctx.engine.get_rules(req_view))
        shared_tips = rules_payload.get("shared_tips", rules_payload.get("tips", []) if req_view in ("default", "shared") else [])
        shared_prefs = rules_payload.get("shared_preferences", rules_payload.get("preferences", []) if req_view in ("default", "shared") else [])
        self._reply(200, {
            **rules_payload,
            "view": "shared" if req_view == "default" else req_view,
            "shared_tips": shared_tips,
            "shared_preferences": shared_prefs,
        })

    def _handle_get_providers(self) -> None:
        live_cfg = self._ctx.live_cfg()
        self._reply(200, {
            "stage1": _serialize_provider(live_cfg.stage1_provider),
            "stage2": _serialize_provider(live_cfg.stage2_provider),
            "presets": _serialize_presets(live_cfg.provider_presets),
            "detected_clis": _detect_local_cli_bins(),
            "supported_types": list(_VALID_PROVIDER_TYPES),
        })

    def _handle_get_schedule(self) -> None:
        ctx = self._ctx
        live_cfg = ctx.live_cfg()
        self._reply(200, {
            "schedule": {
                "scan_interval_minutes": int(live_cfg.schedule.scan_interval_minutes),
                "idle_minutes": max(1, int(round(live_cfg.ingest.idle_seconds / 60))),
                "max_scan_per_run": int(live_cfg.ingest.max_scan_per_run),
                "consolidate_hour": int(live_cfg.schedule.consolidate_hour),
                "consolidate_minute": int(live_cfg.schedule.consolidate_minute),
                "enabled_adapters": list(live_cfg.ingest.enabled_adapters),
                "language": normalize_language(getattr(live_cfg, "language", "auto")),
            },
            "launchd": inspect_launchd_schedule(ctx.home),
        })

    def _route_get(self, query: str, parts: list[str]) -> bool:
        ctx = self._ctx
        if parts == ["api", "tree"]:
            q = parse_qs(query, keep_blank_values=True)
            req_view = q.get("view", ["default"])[0] or "default"
            self._reply(200, _build_tree_payload(ctx.engine, ctx.home, ctx.active_cfg(), view=req_view))
            return True
        if parts == ["api", "stats"]:
            self._handle_get_stats()
            return True
        if parts == ["api", "history"]:
            q = parse_qs(query, keep_blank_values=True)
            req_stamp = (q.get("stamp", [""])[0] or "").strip() or None
            raw_limit = q.get("limit", ["20"])[0] or "20"
            limit_val = max(1, min(50, int(raw_limit)))
            self._reply(200, _build_history_payload(ctx.engine, ctx.home, limit=limit_val, stamp=req_stamp))
            return True
        if parts == ["api", "actions"]:
            self._reply(200, {"actions": ctx.actions.snapshot()})
            return True
        if parts == ["api", "audit"]:
            self._reply(200, ctx.engine.audit_hierarchy())
            return True
        if parts == ["api", "memories"]:
            self._handle_get_memories(query)
            return True
        if len(parts) == 3 and parts[:2] == ["api", "memories"]:
            record = ctx.engine.get_record(parts[2])
            self._reply(200, {"record": _record_json(record, ctx.home)}) if record else self._reply(404, {"error": "not found"})
            return True
        if parts == ["api", "rules"]:
            self._handle_get_rules(query)
            return True
        if parts == ["api", "sessions"]:
            self._reply(200, {"sessions": ctx.state.list_sessions()})
            return True
        if parts == ["api", "import", "sources"]:
            from ..importers import detect_sources
            q = parse_qs(query, keep_blank_values=True)
            proj_path = (q.get("project_path", [""])[0] or "").strip() or None
            self._reply(200, detect_sources(memory_home=ctx.home, project_path=proj_path))
            return True
        if parts == ["api", "providers"]:
            self._handle_get_providers()
            return True
        if parts == ["api", "schedule"]:
            self._handle_get_schedule()
            return True
        return False

    # --- Write handlers (POST / PUT / DELETE) ---

    def _handle_import_preview(self, data: dict[str, Any]) -> None:
        from ..importers import preview_import

        raw_tags = data.get("extra_tags") or []
        if isinstance(raw_tags, str):
            raw_tags = [x.strip() for x in raw_tags.split(",") if x.strip()]
        elif not isinstance(raw_tags, list):
            raise ValueError("extra_tags must be a list or comma-separated string")
        res = preview_import(
            source=str(data.get("source") or "auto"),
            path=str(data.get("path") or "").strip() or None,
            text=str(data.get("text") or ""),
            files=data.get("files") if isinstance(data.get("files"), list) else None,
            split_mode=str(data.get("split_mode") or "auto"),
            default_category=str(data.get("default_category") or ""),
            default_workspace=str(data.get("default_workspace") or ""),
            default_applicability=str(data.get("default_applicability") or "universal"),
            extra_tags=[str(x) for x in raw_tags],
            memory_home=self._ctx.home,
        )
        self._reply(200, res)

    def _handle_import_execute(self, data: dict[str, Any]) -> None:
        from ..importers import execute_import

        items = data.get("items")
        if not isinstance(items, list):
            raise ValueError("items must be a list")
        res = execute_import(
            items,
            memory_home=self._ctx.home,
            create_backup=bool(data.get("create_backup", True)),
            force_unchanged=bool(data.get("force_unchanged", False)),
            run_consolidate=bool(data.get("run_consolidate", False)),
            config=self._ctx.active_cfg(),
        )
        self._reply(200, res)

    def _handle_put_providers(self, data: dict[str, Any]) -> None:
        ctx = self._ctx
        with ctx.state.lock("consolidate", timeout=10.0):
            base_cfg = ctx.live_cfg()
            next_s1 = _parse_provider_update(data.get("stage1"), base_cfg.stage1_provider, "stage1")
            next_s2 = _parse_provider_update(data.get("stage2"), base_cfg.stage2_provider, "stage2")
            base_cfg.stage1_provider = next_s1
            base_cfg.stage2_provider = next_s2
            save_config(base_cfg, ctx.home)
            ctx.cfg.stage1_provider = next_s1
            ctx.cfg.stage2_provider = next_s2
        self._reply(200, {
            "status": "ok",
            "stage1": _serialize_provider(next_s1),
            "stage2": _serialize_provider(next_s2),
            "detected_clis": _detect_local_cli_bins(),
        })

    def _handle_test_provider(self, data: dict[str, Any]) -> None:
        stage_name = str(data.get("stage") or "stage1").strip().lower()
        if stage_name not in ("stage1", "stage2"):
            raise ValueError("stage must be 'stage1' or 'stage2'")
        live_cfg = self._ctx.live_cfg()
        existing_p = live_cfg.stage1_provider if stage_name == "stage1" else live_cfg.stage2_provider
        candidate = _parse_provider_update(data.get("provider"), existing_p, stage_name)
        probe = _probe_provider_config(candidate)
        self._reply(200, {"stage": stage_name, **probe})

    def _handle_put_schedule(self, data: dict[str, Any]) -> None:
        def _req_int(key: str, lo: int, hi: int, label: str) -> int:
            raw_val = data.get(key)
            if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
                raise ValueError(f"{label} must be an integer between {lo} and {hi}")
            ival = int(raw_val)
            if raw_val != ival or ival < lo or ival > hi:
                raise ValueError(f"{label} is out of range ({lo}..{hi})")
            return ival

        scan_min = _req_int("scan_interval_minutes", 5, 1440, "scan_interval_minutes")
        idle_min = _req_int("idle_minutes", 5, 1440, "idle_minutes")
        cons_hour = _req_int("consolidate_hour", 0, 23, "consolidate_hour")
        cons_min = _req_int("consolidate_minute", 0, 59, "consolidate_minute")
        req_lang = data.get("language")
        if req_lang is not None and str(req_lang).strip().lower() not in ("auto", "en", "zh", "en-us", "zh-cn"):
            raise ValueError("language must be one of: auto, en, zh")

        ctx = self._ctx
        with ctx.state.lock("consolidate", timeout=10.0):
            base_cfg = ctx.live_cfg()
            base_cfg.schedule = ScheduleConfig(
                scan_interval_minutes=scan_min,
                consolidate_hour=cons_hour,
                consolidate_minute=cons_min,
            )
            base_cfg.ingest.idle_seconds = idle_min * 60
            if req_lang is not None:
                base_cfg.language = normalize_language(req_lang)
            save_config(base_cfg, ctx.home)
            ctx.cfg.schedule = base_cfg.schedule
            ctx.cfg.ingest.idle_seconds = base_cfg.ingest.idle_seconds
            ctx.cfg.language = base_cfg.language
            ld_result = apply_launchd_schedule(ctx.home, base_cfg.schedule)
        self._reply(200, {
            "schedule": {
                "scan_interval_minutes": scan_min,
                "idle_minutes": idle_min,
                "max_scan_per_run": int(base_cfg.ingest.max_scan_per_run),
                "consolidate_hour": cons_hour,
                "consolidate_minute": cons_min,
                "enabled_adapters": list(base_cfg.ingest.enabled_adapters),
                "language": base_cfg.language,
            },
            "launchd": ld_result,
        })

    def _handle_memory_write(self, method: str, record_id: str, data: dict[str, Any]) -> None:
        ctx = self._ctx
        with ctx.state.lock("consolidate", timeout=10.0):
            record = ctx.engine.get_record(record_id)
            if not record:
                self._reply(404, {"error": "not found"})
                return
            _require_managed_record(record.category)
            if method == "PUT":
                if record.source_file and record.source_sha256 and record.category != "task_group":
                    if _disk_source_sha256(record, ctx.home) != record.source_sha256:
                        self._reply(409, {"error": "磁盘文件已被外部修改或删除，请先执行「重建搜索索引」或刷新后再保存。"})
                        return
                if "expected_version" in data and data["expected_version"] != _record_json(record, ctx.home)["version"]:
                    self._reply(409, {"error": "文档已被其他操作更新，请刷新后再保存。"})
                    return
                saved = ctx.engine.upsert_record(_edit_record(data, record), mark_consolidated=False)
                result: dict[str, Any] = {"record": _record_json(saved, ctx.home)}
            else:
                result = {"deleted": ctx.engine.delete_record(record_id)}
        self._reply(200, result)

    def _handle_memory_archive(self, record_id: str, data: dict[str, Any]) -> None:
        if not isinstance(data.get("active"), bool):
            raise ValueError("active must be a boolean")
        ctx = self._ctx
        with ctx.state.lock("consolidate", timeout=10.0):
            record = ctx.engine.archive_record(record_id, active=data["active"])
        self._reply(200, {"record": _record_json(record, ctx.home)}) if record else self._reply(404, {"error": "not found"})

    def _handle_memory_attach(self, record_id: str, data: dict[str, Any]) -> None:
        group_title = str(data.get("group_title") or "").strip()
        if not group_title:
            raise ValueError("group_title is required")
        ctx = self._ctx
        with ctx.state.lock("consolidate", timeout=15.0):
            record = ctx.engine.get_record(record_id)
            if not record:
                self._reply(404, {"error": "not found"})
                return
            attach_res = _attach_record_bridge(ctx.engine, ctx.home, record, group_title)
        self._reply(200, attach_res)

    def _handle_put_rules(self, data: dict[str, Any]) -> None:
        tips, prefs = data.get("tips"), data.get("preferences")
        req_view = str(data.get("view", "default") or "default")
        if not all(isinstance(x, list) and all(isinstance(y, str) for y in x) for x in (tips, prefs)):
            raise ValueError("tips and preferences must be lists of strings")
        ctx = self._ctx
        cur_cfg = ctx.active_cfg()
        with ctx.state.lock("consolidate", timeout=10.0):
            if "expected_version" in data and data["expected_version"] != _rules_json(ctx.engine.get_rules(req_view))["version"]:
                self._reply(409, {"error": "规则已被其他操作更新，请刷新后再保存。"})
                return
            result = ctx.engine.save_rules(tips=tips, preferences=prefs, view=req_view)
            synced = sync_current_instructions(ctx.engine, ctx.state, cur_cfg) if data.get("sync", True) else []
        self._reply(200, {
            "rules": _rules_json(result),
            "view": "shared" if req_view == "default" else req_view,
            "synced_targets": synced,
        })

    def _handle_dedupe_rules(self, data: dict[str, Any]) -> None:
        from ..rules import bullet_key, rule_overlap_ratio

        section = str(data.get("section") or "").strip()
        remove_rule = str(data.get("remove_rule") or "").strip()
        keep_rule = str(data.get("keep_rule") or "").strip()
        req_view = str(data.get("view") or "shared").strip()
        if section not in ("tips", "preferences"):
            raise ValueError("section must be 'tips' or 'preferences'")
        if not remove_rule or not keep_rule:
            raise ValueError("remove_rule and keep_rule are required")
        if bullet_key(remove_rule) == bullet_key(keep_rule):
            raise ValueError("remove_rule and keep_rule must differ")
        if rule_overlap_ratio(remove_rule, keep_rule) < 0.65:
            raise ValueError("rules are not near-duplicates (overlap < 0.65)")
        if req_view not in _VALID_DEDUPE_VIEWS:
            raise ValueError("invalid dedupe view: " + req_view)

        ctx = self._ctx
        cur_cfg = ctx.active_cfg()
        rem_key = bullet_key(remove_rule)
        keep_key = bullet_key(keep_rule)
        candidate_views = _VALID_DEDUPE_VIEWS[req_view]
        removed_from: str | None = None
        promoted_to_shared = False

        with ctx.state.lock("consolidate", timeout=10.0):
            keep_views: list[str] = []
            keep_text_by_view: dict[str, str] = {}
            for v_probe in ("shared", "agy_only", "codex_only"):
                r_probe = ctx.engine.get_rules(v_probe)
                for item in r_probe.get(section, []):
                    if bullet_key(item) == keep_key:
                        keep_views.append(v_probe)
                        keep_text_by_view[v_probe] = item
                        break
            if not keep_views:
                self._reply(409, {"error": "待保留的规则已不存在，请刷新后重试。"})
                return
            for v_name in candidate_views:
                cur_rules = ctx.engine.get_rules(v_name)
                sec_items = list(cur_rules.get(section, []))
                filtered = [x for x in sec_items if bullet_key(x) != rem_key]
                if len(filtered) >= len(sec_items):
                    continue
                # If removing a shared rule in favor of a single-client rule, promote the kept rule
                # into `shared` so the opposite client never silently loses coverage.
                if v_name == "shared" and "shared" not in keep_views:
                    filtered.append(keep_text_by_view[keep_views[0]])
                    promoted_to_shared = True
                ctx.engine.save_rules(
                    tips=filtered if section == "tips" else list(cur_rules.get("tips", [])),
                    preferences=filtered if section == "preferences" else list(cur_rules.get("preferences", [])),
                    view=v_name,
                )
                if promoted_to_shared:
                    for src_v in keep_views:
                        if src_v in ("agy_only", "codex_only"):
                            src_rules = ctx.engine.get_rules(src_v)
                            src_filtered = [x for x in src_rules.get(section, []) if bullet_key(x) != keep_key]
                            ctx.engine.save_rules(
                                tips=src_filtered if section == "tips" else list(src_rules.get("tips", [])),
                                preferences=src_filtered if section == "preferences" else list(src_rules.get("preferences", [])),
                                view=src_v,
                            )
                removed_from = v_name
                break
            if removed_from is None:
                self._reply(409, {"error": "待移除的重复规则已不存在，请刷新后重试。"})
                return
            synced = sync_current_instructions(ctx.engine, ctx.state, cur_cfg) if data.get("sync", True) else []

        self._reply(200, {
            "status": "ok",
            "removed_from": removed_from,
            "promoted_to_shared": promoted_to_shared,
            "section": section,
            "synced_targets": synced,
            "audit": ctx.engine.audit_hierarchy(),
        })

    def _handle_ignore_session(self, data: dict[str, Any]) -> None:
        from ..pipelines.async_pipeline import purge_session_dirty

        if not isinstance(data.get("ignored"), bool) or not str(data.get("session_key", "")).strip():
            raise ValueError("session_key and boolean ignored are required")
        ctx = self._ctx
        session_key = str(data["session_key"])
        result = ctx.state.set_ignored(session_key, ignored=data["ignored"], reason="ui")
        payload: dict[str, Any] = {"session": result}
        try:
            with ctx.state.lock("consolidate", timeout=1.5):
                purge_session_dirty(ctx.state, ctx.engine, session_key)
            payload["purge_deferred"] = False
        except (TimeoutError, BlockingIOError):
            payload["purge_deferred"] = True
        self._reply(200, payload)

    def _handle_run_action(self, action: str, data: dict[str, Any]) -> None:
        if action not in _ACTION_NAMES:
            self._reply(404, {"error": "not found"})
            return
        ctx = self._ctx
        mode, run_state, ev = ctx.actions.acquire(action)
        if mode == "conflict":
            self._reply(409, {"error": "同类任务正在执行中，请稍候完成后再试。"})
            return
        if mode == "wait":
            assert run_state is not None
            if ev is not None:
                ev.wait()
            done_state = ctx.actions.read_state(run_state)
            if done_state.get("status") == "error":
                raise RuntimeError(done_state.get("error") or "action failed")
            self._reply(200, done_state.get("result") or {"status": "ok"})
            return
        assert run_state is not None
        try:
            result = _execute_ui_action(ctx, action, data)
        except Exception as exc:
            ctx.actions.finish(run_state, ev, error=str(exc))
            raise
        ctx.actions.finish(run_state, ev, result=result)
        self._reply(200, result)

    def _route_write(self, method: str, parts: list[str], data: dict[str, Any]) -> bool:
        if method == "POST" and parts == ["api", "import", "preview"]:
            self._handle_import_preview(data)
            return True
        if method == "POST" and parts == ["api", "import", "execute"]:
            self._handle_import_execute(data)
            return True
        if method == "PUT" and parts == ["api", "providers"]:
            self._handle_put_providers(data)
            return True
        if method == "POST" and parts == ["api", "providers", "test"]:
            self._handle_test_provider(data)
            return True
        if method == "PUT" and parts == ["api", "schedule"]:
            self._handle_put_schedule(data)
            return True
        if method == "POST" and parts == ["api", "memories"]:
            ctx = self._ctx
            with ctx.state.lock("consolidate", timeout=10.0):
                saved = ctx.engine.upsert_record(_edit_record(data), mark_consolidated=False)
            self._reply(201, {"record": _record_json(saved, ctx.home)})
            return True
        if len(parts) == 3 and parts[:2] == ["api", "memories"] and method in ("PUT", "DELETE"):
            self._handle_memory_write(method, parts[2], data)
            return True
        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "memories"] and parts[3] == "archive":
            self._handle_memory_archive(parts[2], data)
            return True
        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "memories"] and parts[3] == "attach":
            self._handle_memory_attach(parts[2], data)
            return True
        if method == "PUT" and parts == ["api", "rules"]:
            self._handle_put_rules(data)
            return True
        if method == "POST" and parts == ["api", "rules", "dedupe"]:
            self._handle_dedupe_rules(data)
            return True
        if method == "POST" and parts == ["api", "sessions", "ignore"]:
            self._handle_ignore_session(data)
            return True
        if method == "POST" and len(parts) == 3 and parts[:2] == ["api", "actions"]:
            self._handle_run_action(parts[2], data)
            return True
        return False

    def _route(self) -> None:
        if not self._allowed():
            self._reply(403, {"error": "invalid host or origin"})
            return
        url = urlsplit(self.path)
        path = url.path
        method = self.command
        if path == "/favicon.ico" and method == "GET":
            self._reply(204, "", html=True)
            return
        if method == "GET" and path in STATIC_ROUTES:
            filename, mime_type = STATIC_ROUTES[path]
            self._reply(200, _read_static_text(filename), content_type=mime_type)
            return
        parts = [unquote(part) for part in path.strip("/").split("/")]
        if not parts or parts[0] != "api":
            self._reply(404, {"error": "not found"})
            return
        if method == "GET":
            if not self._route_get(url.query, parts):
                self._reply(404, {"error": "not found"})
            return
        body_limit = 5_000_000 if (len(parts) >= 2 and parts[:2] == ["api", "import"]) else 1_000_000
        data = self._body(max_bytes=body_limit) if method in ("POST", "PUT", "DELETE") else {}
        if not self._route_write(method, parts, data):
            self._reply(404, {"error": "not found"})

    def _dispatch(self) -> None:
        try:
            self._route()
        except (BrokenPipeError, ConnectionResetError):
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            try:
                self._reply(400, {"error": str(exc)})
            except (BrokenPipeError, ConnectionResetError):
                return
        except Exception as exc:
            try:
                self._reply(500, {"error": str(exc)})
            except (BrokenPipeError, ConnectionResetError):
                return

    do_GET = do_POST = do_PUT = do_DELETE = _dispatch


def create_ui_server(*, memory_home: str | Path | None = None, port: int = 0,
                     config: Any = None) -> ThreadingHTTPServer:
    from ..storage import StateManager, StorageEngine

    home = resolve_memory_home(memory_home)
    cfg = config or load_config(home)
    server = _LocalThreadingHTTPServer(("127.0.0.1", port), _UIRequestHandler)
    server.ctx = _UIContext(
        home=home,
        cfg=cfg,
        explicit_config=config,
        engine=StorageEngine(memory_home=home),
        state=StateManager(memory_home=home),
        actions=_ActionTracker(),
    )
    return server


def probe_running_ui(port: int, memory_home: str | Path | None = None) -> bool:
    import urllib.request

    if port <= 0:
        return False
    home = resolve_memory_home(memory_home)
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/stats",
        headers={"Host": f"127.0.0.1:{port}"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return Path(data.get("memory_home", "")).resolve() == home.resolve()
    except (OSError, ValueError, TypeError):
        return False


def serve_ui(*, memory_home: str | Path | None = None, port: int = 0,
             open_browser: bool = True, config: Any = None) -> None:
    if port > 0 and probe_running_ui(port, memory_home):
        url = f"http://127.0.0.1:{port}/"
        print(f"TriMemory already running: {url}", flush=True)
        if open_browser:
            webbrowser.open(url)
        return
    server = create_ui_server(memory_home=memory_home, port=port, config=config)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"TriMemory: {url} (Ctrl-C to stop)", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

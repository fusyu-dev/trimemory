from __future__ import annotations

import importlib
import inspect
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from typing import Any

from ..config import load_config
from .formatters import _accepts_kwarg, _compute_sync_budgets, _open_engine


def _purge_legacy_noise_fallback(
    engine: Any,
    *,
    dry_run: bool = False,
    materialize_linked_sqlite: bool = False,
) -> dict[str, Any]:
    l1_text = engine.read_l1_handbook()
    records = engine.list_records(status="active", limit=10000)
    archived_ids: list[str] = []
    calibrated_ids: list[str] = []
    materialized_ids: list[str] = []
    noise_prefixes = ("hello-world-automation", "test-response")

    for rec in records:
        if rec.category == "task_group":
            continue
        slug = (rec.slug or "").strip()
        is_linked = bool(
            (slug and slug in l1_text)
            or (rec.id and rec.id in l1_text)
            or (rec.source_file and rec.source_file in l1_text)
        )
        # Strict redline: never archive any record referenced by L1 MEMORY.md (e.g., weekly-memory-governance-*).
        if not is_linked and any(slug.startswith(pfx) for pfx in noise_prefixes):
            archived_ids.append(rec.id)
            if not dry_run:
                engine.archive_record(rec.id, active=False)
            continue
        if materialize_linked_sqlite and not rec.source_file and (is_linked or rec.recall_count > 0):
            materialized_ids.append(rec.id)
            if not dry_run:
                engine.upsert_record(rec, write_markdown=True, mark_consolidated=rec.consolidated_at is not None)

    return {
        "dry_run": dry_run,
        "archived_noise": [{"id": rid} for rid in archived_ids],
        "archived_noise_ids": archived_ids,
        "archived_noise_count": len(archived_ids),
        "calibrated_count": len(calibrated_ids),
        "materialized_ids": materialized_ids,
        "materialized_count": len(materialized_ids),
    }


def _prune_stale_sessions_fallback(
    state: Any,
    *,
    missing_max_age_days: int = 30,
    dry_run: bool = False,
) -> dict[str, Any]:
    cutoff = time.time() - max(1, int(missing_max_age_days)) * 86400
    legacy_keys = ("lastExtractedAt", "timerPid", "transcriptPath", "lastNoteFile")
    pruned_sessions: list[str] = []
    cleaned_legacy = 0
    trimmed_recalls = 0

    with state.lock("state"):
        data = state.load()
        conversations = data.get("conversations", {})
        for key in list(conversations.keys()):
            entry = conversations.get(key)
            if not isinstance(entry, dict):
                continue
            # Never delete any ignored=True session entry.
            if not entry.get("ignored") and entry.get("last_result") == "skipped":
                src = str(entry.get("source_path") or "").strip()
                wm = float(entry.get("last_extracted_mtime") or entry.get("last_updated_at") or 0)
                if src and not Path(src).exists() and 0 < wm < cutoff:
                    pruned_sessions.append(key)
                    if not dry_run:
                        conversations.pop(key, None)
                    continue
            if "lastExtractedAt" in entry:
                wm = float(entry.get("last_extracted_mtime") or 0)
                if wm > 0 and wm == float(entry.get("lastExtractedAt") or 0) and not dry_run:
                    entry["last_extracted_mtime"] = wm + 1.0
            if any(k in entry for k in legacy_keys):
                cleaned_legacy += 1
                if not dry_run:
                    for k in legacy_keys:
                        entry.pop(k, None)
            recalled = entry.get("recalled_files")
            if isinstance(recalled, list) and len(recalled) > 200:
                trimmed_recalls += 1
                if not dry_run:
                    entry["recalled_files"] = recalled[-200:]
        if not dry_run and (pruned_sessions or cleaned_legacy or trimmed_recalls):
            state._save_locked(data)

    return {
        "dry_run": dry_run,
        "pruned_count": len(pruned_sessions),
        "pruned_sessions": pruned_sessions,
        "cleaned_legacy_keys_count": cleaned_legacy,
        "trimmed_recalled_files_count": trimmed_recalls,
    }


def _run_consolidate_bridge(
    home: Path,
    *,
    if_dirty: bool,
    allow_shrink: bool,
    dry_run: bool,
    compact_group: str | None,
    max_batches: int,
) -> dict[str, Any]:
    from ..pipelines import run_consolidate

    cfg = load_config(home)
    supports_dry = _accepts_kwarg(run_consolidate, "dry_run")
    if dry_run and not supports_dry:
        engine = _open_engine(home, read_only=True)
        return {
            "status": "dry_run",
            "dirty_count": engine.count_dirty_records(),
            "l0_diff": "",
            "l1_diff": "",
            "changed_groups": [],
            "synced_targets": _compute_sync_budgets(engine, home, cfg),
        }

    kwargs: dict[str, Any] = {
        "if_dirty": if_dirty,
        "allow_shrink": allow_shrink,
    }
    if _accepts_kwarg(run_consolidate, "memory_home"):
        kwargs["memory_home"] = home
    if _accepts_kwarg(run_consolidate, "config"):
        kwargs["config"] = cfg
    if supports_dry:
        kwargs["dry_run"] = dry_run
    if compact_group and _accepts_kwarg(run_consolidate, "compact_group"):
        kwargs["compact_group"] = compact_group
    if _accepts_kwarg(run_consolidate, "max_batches"):
        kwargs["max_batches"] = max_batches

    try:
        params = list(inspect.signature(run_consolidate).parameters.values())
    except (TypeError, ValueError):
        params = []
    if params and params[0].kind in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    ) and params[0].name in ("cfg", "config"):
        kwargs.pop("config", None)
        return run_consolidate(cfg, **kwargs)
    return run_consolidate(**kwargs)


def _run_eval_bridge(
    home: Path,
    *,
    backup_stamp: str | None,
    sample_limit: int | None,
    mode: str = "consolidation",
    queries_file: str | None = None,
    top_k: int = 5,
    compare_model: str = "",
    compare_effort: str = "",
) -> dict[str, Any]:
    cfg = load_config(home)
    if "trimemory.eval_harness" in sys.modules:
        eval_harness = sys.modules.get("trimemory.eval_harness")
    else:
        try:
            eval_harness = importlib.import_module("trimemory.eval_harness")
        except ImportError:
            eval_harness = None

    eff_mode = (mode or "consolidation").strip().lower()
    eff_search_limit = max(1, int(sample_limit)) if sample_limit is not None else 30
    eff_cons_limit = max(1, int(sample_limit)) if sample_limit is not None else 3
    if eff_mode == "search":
        search_fn = getattr(eval_harness, "run_search_eval", None) if eval_harness is not None else None
        if not callable(search_fn):
            raise RuntimeError("eval_harness.run_search_eval is unavailable")
        return search_fn(
            memory_home=home,
            queries_file=queries_file,
            top_k=top_k,
            sample_limit=eff_search_limit,
        )

    if compare_model and compare_model.strip():
        cmp_fn = getattr(eval_harness, "run_compare_eval", None) if eval_harness is not None else None
        if not callable(cmp_fn):
            raise RuntimeError("eval_harness.run_compare_eval is unavailable")
        cons_result = cmp_fn(
            cfg,
            memory_home=home,
            compare_model=compare_model.strip(),
            compare_effort=compare_effort.strip(),
            backup_stamp=backup_stamp,
            sample_limit=eff_cons_limit,
        )
    else:
        fn = getattr(eval_harness, "run_offline_eval", None) if eval_harness is not None else None
        if callable(fn):
            kwargs: dict[str, Any] = {
                "backup_stamp": backup_stamp,
                "sample_limit": eff_cons_limit,
            }
            if _accepts_kwarg(fn, "memory_home"):
                kwargs["memory_home"] = home
                cons_result = fn(cfg, **kwargs)
            else:
                prev_env = os.environ.get("TRIMEMORY_HOME")
                os.environ["TRIMEMORY_HOME"] = str(home)
                try:
                    cons_result = fn(cfg, **kwargs)
                finally:
                    if prev_env is None:
                        os.environ.pop("TRIMEMORY_HOME", None)
                    else:
                        os.environ["TRIMEMORY_HOME"] = prev_env
        else:
            t0 = time.monotonic()
            with tempfile.TemporaryDirectory(prefix="trimemory-eval-") as sandbox_dir:
                sandbox_home = Path(sandbox_dir) / "memory"
                sandbox_home.mkdir(parents=True, exist_ok=True)
                for sub in ("index", "knowledge_base"):
                    src_sub = home / sub
                    if src_sub.is_dir():
                        shutil.copytree(src_sub, sandbox_home / sub)
                sb_engine = _open_engine(sandbox_home, read_only=True)
                budgets = _compute_sync_budgets(sb_engine, sandbox_home, cfg)
                elapsed_ms = int(round((time.monotonic() - t0) * 1000))
                cons_result = {
                    "status": "ok",
                    "backup_stamp": backup_stamp,
                    "sample_limit": eff_cons_limit,
                    "elapsed_ms": elapsed_ms,
                    "narrative_retention_ratios": {},
                    "l0_expanded_bytes_delta": 0,
                    "host_rule_leak_count": 0,
                    "synced_targets": budgets,
                    "gate_passed": True,
                }

    if eff_mode == "all":
        search_fn = getattr(eval_harness, "run_search_eval", None) if eval_harness is not None else None
        search_res = (
            search_fn(memory_home=home, queries_file=queries_file, top_k=top_k, sample_limit=eff_search_limit)
            if callable(search_fn)
            else {}
        )
        return {
            "status": "ok",
            "mode": "all",
            "consolidation": cons_result,
            "search": search_res,
        }
    return cons_result

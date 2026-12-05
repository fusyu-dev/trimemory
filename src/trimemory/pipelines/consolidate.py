from __future__ import annotations

import contextlib
import difflib
import inspect
import json
import time
from pathlib import Path
from typing import Any

from ..config import load_config, resolve_memory_home
from ..hierarchy import (
    clean_group_narrative,
    parse_l1_groups,
    resolve_superseded_records,
    validate_l1_narratives,
    workspaces_overlap,
)
from ..models import MemoryRecord, SafetyGateError
from ..rules import bullet_key, section_rule_blocks
from ..sync_targets import sync_instruction_targets
from .common import (
    _UNSET,
    _active_records,
    _check_dirty_privacy,
    _iso_now,
    _record_pipeline_run_summary,
    _set_host_static_rules,
    _text_sha256,
    _views_sha256,
    finish_pending_consolidations,
)


def _consolidation_state_stamp(home: Path) -> str:
    cs_path = home / "index" / "consolidation_state.json"
    if not cs_path.is_file():
        return ""
    try:
        return _text_sha256(cs_path.read_text(encoding="utf-8"))
    except OSError:
        return ""


def _compute_changed_groups(old_l1: str, new_l1: str, statuses: dict[str, Any]) -> list[dict[str, Any]]:
    old_map = {g.title.casefold(): g for g in parse_l1_groups(old_l1, statuses) if g.is_active}
    new_list = [g for g in parse_l1_groups(new_l1, statuses) if g.is_active]
    new_keys = {g.title.casefold() for g in new_list}
    changed: list[dict[str, Any]] = []
    for ng in new_list:
        nk = ng.title.casefold()
        after_len = len(clean_group_narrative(ng))
        prior = old_map.get(nk)
        if prior is None:
            changed.append(
                {"title": ng.title, "action": "added", "before_chars": 0, "after_chars": after_len, "delta_chars": after_len}
            )
        else:
            before_len = len(clean_group_narrative(prior))
            if old_l1[prior.start:prior.end] != new_l1[ng.start:ng.end]:
                changed.append(
                    {
                        "title": ng.title,
                        "action": "updated",
                        "before_chars": before_len,
                        "after_chars": after_len,
                        "delta_chars": after_len - before_len,
                    }
                )
    for ok, og in old_map.items():
        if ok not in new_keys:
            before_len = len(clean_group_narrative(og))
            changed.append(
                {
                    "title": og.title,
                    "action": "superseded",
                    "before_chars": before_len,
                    "after_chars": 0,
                    "delta_chars": -before_len,
                }
            )
    return changed


def _validate_patch_in_memory(
    engine: Any,
    patch: Any,
    old_l0: str,
    old_l1: str,
    *,
    allow_shrink: bool,
    allowed_revoked_bullets: set[str],
) -> tuple[str, dict[str, str]]:
    from ..storage.engine import _parse_markdown, _preserve_group_status

    if not allow_shrink:
        metadata, _ = _parse_markdown(old_l1)
        validate_l1_narratives(
            old_l1,
            patch.updated_l1_handbook,
            group_statuses=metadata.get("trimemory_task_groups") or metadata.get("agent_memory_task_groups"),
            revoked_groups=patch.revoked_l1_groups,
        )
    for heading in ("General Tips", "User preferences"):
        if not allow_shrink:
            old_keys = {bullet_key(item) for item in section_rule_blocks(old_l0, heading)}
            new_keys = {bullet_key(item) for item in section_rule_blocks(patch.updated_l0_summary, heading)}
            allowed = {bullet_key(item) for item in allowed_revoked_bullets} | set(patch.rescoping_revoked)
            if old_keys - new_keys - allowed:
                raise SafetyGateError("refusing to remove protected rules from " + heading)

    new_l1 = _preserve_group_status(old_l1, patch.updated_l1_handbook)
    preview_views: dict[str, str] = {"shared": patch.updated_l0_summary}
    for client in ("agy", "codex"):
        proposed = getattr(patch, "updated_l0_" + client)
        if proposed.strip():
            rules = engine._rule_lists(proposed)
        else:
            rules = engine._load_specific(client, old_l0)
            revoked = {bullet_key(item) for item in allowed_revoked_bullets} | set(patch.rescoping_revoked)
            rules = {
                k: [item for item in values if bullet_key(item) not in revoked]
                for k, values in rules.items()
            }
        specific = engine._specific_rules(patch.updated_l0_summary, rules)
        preview_views[client] = engine._compile_view(patch.updated_l0_summary, specific, client=client)
    return new_l1, preview_views


def run_consolidate(
    cfg: Any = None,
    *,
    memory_home: str | Path | None = None,
    if_dirty: Any = _UNSET,
    sync_targets: bool = True,
    allow_shrink: bool = False,
    compact_group: str | None = None,
    dry_run: bool = False,
    max_batches: int = 3,
    config: Any = None,
    provider_override: Any = None,
    max_conflict_retries: int | None = None,
) -> dict[str, Any]:
    from ..providers import create_provider
    from ..rules import resolve_revoked_bullets
    from ..storage import StateManager, StorageEngine
    from ..storage.engine import _parse_markdown
    from ..strategies import get_strategy

    t0 = time.perf_counter()
    passed_cfg = cfg if cfg is not None else config
    home = resolve_memory_home(memory_home or getattr(passed_cfg, "memory_home", None))
    compact_clean = (compact_group or "").strip() or None
    if compact_clean is not None:
        effective_if_dirty = False
    elif if_dirty is not _UNSET:
        effective_if_dirty = bool(if_dirty)
    else:
        effective_if_dirty = False if cfg is not None else True

    batch_limit = 1 if (dry_run or compact_clean is not None or allow_shrink) else max(1, int(max_batches))
    engine = StorageEngine(memory_home=home, read_only=dry_run)
    state = StateManager(memory_home=home, read_only=dry_run)

    def _finish_return(payload: dict[str, Any], *, keep_minimal: bool = False) -> dict[str, Any]:
        dur = int(round((time.perf_counter() - t0) * 1000))
        ts = _iso_now()
        summary_entry = {**payload, "duration_ms": dur, "timestamp": ts}
        if not dry_run:
            _record_pipeline_run_summary(
                state,
                "consolidate",
                summary_entry,
                fsync_fallback=not keep_minimal,
            )
        if keep_minimal:
            return payload
        payload.setdefault("duration_ms", dur)
        payload.setdefault("timestamp", ts)
        return payload

    total_processed = 0
    initial_dirty_count: int | None = None
    changelogs: list[str] = []
    last_applied: dict[str, Any] = {}
    last_synced: list[dict[str, Any]] = []
    compacted_titles: list[str] = []

    try:
        stop_batches = False
        for batch_idx in range(batch_limit):
            conflict_attempt = 0
            while True:
                cons_lock = contextlib.nullcontext() if dry_run else state.lock("consolidate", timeout=10.0)
                with cons_lock:
                    eff_cfg = passed_cfg or load_config(home)
                    recovery = (
                        {"completed": 0, "superseded_count": 0, "deferred": 0, "synced_targets": []}
                        if dry_run
                        else finish_pending_consolidations(engine, state, eff_cfg, sync_targets=sync_targets)
                    )
                    dirty_count = engine.count_dirty_records()
                    if initial_dirty_count is None:
                        initial_dirty_count = dirty_count
                    if batch_idx > 0 and dirty_count == 0:
                        stop_batches = True
                        break
                    if effective_if_dirty and dirty_count == 0:
                        if dry_run:
                            preview_synced = (
                                sync_instruction_targets(
                                    l0_summary=engine.read_l0_summary(),
                                    l0_by_view=engine.read_l0_views(),
                                    targets=eff_cfg.instruction_targets,
                                    memory_home=home,
                                    dry_run=True,
                                    target_views=eff_cfg.target_views,
                                )
                                if sync_targets
                                else []
                            )
                            return _finish_return(
                                {
                                    "status": "dry_run",
                                    "dirty_count": 0,
                                    "processed_count": 0,
                                    "changelog": "",
                                    "l0_diff": "",
                                    "l1_diff": "",
                                    "changed_groups": [],
                                    "synced_targets": preview_synced,
                                }
                            )
                        if recovery["completed"] or recovery["deferred"]:
                            return _finish_return(
                                {
                                    "status": "sync_deferred" if recovery["deferred"] else "recovered_pending",
                                    "dirty_count": 0,
                                    **recovery,
                                }
                            )
                        if sync_targets and state.load().get("instruction_sync_pending"):
                            from . import async_pipeline as _ap
                            synced = _ap.sync_current_instructions(engine, state, eff_cfg)
                            return _finish_return({"status": "sync_retried", "dirty_count": 0, "synced_targets": synced})
                        return _finish_return({"status": "skipped_clean", "dirty_count": 0}, keep_minimal=True)

                    state_lock = contextlib.nullcontext() if dry_run else state.lock("state")
                    with state_lock:
                        pending = [
                            r
                            for r in _active_records(engine)
                            if r.consolidated_at is None or r.updated_at > r.consolidated_at
                        ]
                        blocked = _check_dirty_privacy(state, engine, pending, eff_cfg, dry_run=dry_run)
                    dirty_count = engine.count_dirty_records()
                    if batch_idx > 0 and dirty_count == 0:
                        stop_batches = True
                        break
                    if effective_if_dirty and dirty_count == 0:
                        if dry_run:
                            return _finish_return(
                                {
                                    "status": "dry_run",
                                    "dirty_count": 0,
                                    "processed_count": 0,
                                    "changelog": "",
                                    "l0_diff": "",
                                    "l1_diff": "",
                                    "changed_groups": [],
                                    "synced_targets": [],
                                }
                            )
                        if sync_targets and state.load().get("instruction_sync_pending"):
                            from . import async_pipeline as _ap
                            synced = _ap.sync_current_instructions(engine, state, eff_cfg)
                            return _finish_return({"status": "sync_retried", "dirty_count": 0, "synced_targets": synced})
                        return _finish_return({"status": "skipped_clean", "dirty_count": 0}, keep_minimal=True)

                    if compact_clean is not None:
                        # Single-chapter compaction freezes all other L1 chapters; never consume unrelated dirty records.
                        dirty = []
                    else:
                        dirty = engine.get_dirty_records(max_chars=80000, exclude_ids=blocked)
                    if not dirty and blocked and compact_clean is None:
                        if batch_idx > 0 and total_processed > 0:
                            stop_batches = True
                            break
                        return _finish_return({"status": "skipped_unverified", "dirty_count": dirty_count})
                    if batch_idx > 0 and not dirty:
                        stop_batches = True
                        break

                    requests: list[tuple[MemoryRecord, list[str], dict[str, Any]]] = []
                    revoked_rules = []
                    for record in dirty:
                        try:
                            data = json.loads(record.raw_memory)
                        except (TypeError, ValueError):
                            continue
                        if not isinstance(data, dict):
                            continue
                        if record.id.startswith("remember-") and isinstance(data.get("revoked_rules"), list):
                            revoked_rules.extend(item for item in data["revoked_rules"] if isinstance(item, str) and item)
                        raw_slugs = data.get("superseded_slugs")
                        if isinstance(raw_slugs, list):
                            requests.append(
                                (record, [item.strip() for item in raw_slugs if isinstance(item, str) and item.strip()], data)
                            )
                    dirty_ids = [record.id for record in dirty]
                    all_active = _active_records(engine)
                    candidate_targets = [
                        item
                        for item in all_active
                        if item.category in ("rollout", "troubleshooting", "note") and (item.workspace or "").strip()
                    ]
                    adjacency: dict[str, set[str]] = {}
                    for src_rec, slugs, _ in requests:
                        explicit = src_rec.id.startswith("remember-")
                        pool = all_active if explicit else [r for r in candidate_targets if r.updated_at <= src_rec.updated_at]
                        for item in resolve_superseded_records(src_rec, slugs, pool):
                            if not explicit and not (src_rec.workspace.strip() and workspaces_overlap(item.workspace, src_rec.workspace)):
                                continue
                            if (not explicit or item.id in dirty_ids) and src_rec.updated_at < item.updated_at:
                                continue
                            adjacency.setdefault(src_rec.id, set()).add(item.id)

                    def _can_reach(start: str, goal: str) -> bool:
                        seen: set[str] = set()
                        stack = [start]
                        while stack:
                            cur = stack.pop()
                            if cur == goal:
                                return True
                            if cur in seen:
                                continue
                            seen.add(cur)
                            stack.extend(adjacency.get(cur, ()))
                        return False

                    acyclic = {src: {dst for dst in dsts if not _can_reach(dst, src)} for src, dsts in adjacency.items()}
                    explicit_ids = {dst for src, dsts in acyclic.items() if src.startswith("remember-") for dst in dsts}
                    passive_ids = {dst for src, dsts in acyclic.items() if not src.startswith("remember-") for dst in dsts} - explicit_ids
                    active_superseded = [item for item in all_active if item.id in explicit_ids]
                    passive_superseded = [item for item in all_active if item.id in passive_ids]
                    for record, _, data in requests:
                        data["superseded_slugs"] = sorted(acyclic.get(record.id, ()))
                        record.raw_memory = json.dumps(data, ensure_ascii=False)
                    current_l0 = engine.read_l0_summary()
                    current_l1 = engine.read_l1_handbook()
                    current_views = engine.read_l0_views()
                    baseline_l0_sha = _text_sha256(current_l0)
                    baseline_l1_sha = _text_sha256(current_l1)
                    baseline_views_sha = _views_sha256(current_views)
                    baseline_cs_sha = _consolidation_state_stamp(home)
                    baseline_pending_ids = {p["id"] for p in engine.pending_consolidations()}
                    baseline_dirty_versions = {record.id: record.updated_at for record in dirty}
                    baseline_superseded_versions = {
                        item.id: item.updated_at for item in [*active_superseded, *passive_superseded]
                    }
                    provider = provider_override or create_provider(
                        eff_cfg.stage2_provider,
                        memory_home=None if dry_run else home,
                    )
                    strategy = get_strategy(eff_cfg.strategy)
                    _set_host_static_rules(strategy, engine, eff_cfg)
                    set_views = getattr(strategy, "set_l0_views", None)
                    if callable(set_views):
                        set_views(current_views)
                    set_passive = getattr(strategy, "set_passive_superseded", None)
                    if callable(set_passive):
                        set_passive(passive_superseded)

                # Release consolidate lock during slow Stage-2 model call.
                strat_kwargs: dict[str, Any] = {
                    "provider": provider,
                    "dirty_records": dirty,
                    "current_l0_summary": current_l0,
                    "current_l1_handbook": current_l1,
                    "mode": "batch_daily",
                    "superseded_records": active_superseded,
                    "revoked_rules": revoked_rules,
                    "allow_shrink": allow_shrink,
                }
                if compact_clean is not None and "compact_group" in inspect.signature(strategy.run_consolidation).parameters:
                    strat_kwargs["compact_group"] = compact_clean
                patch = strategy.run_consolidation(**strat_kwargs)
                patch.processed_ids = dirty_ids
                superseded_ids = explicit_ids | passive_ids
                allowed_revoked = resolve_revoked_bullets(current_l0, active_superseded, revoked_rules)

                if dry_run:
                    new_l1_preview, preview_views = _validate_patch_in_memory(
                        engine,
                        patch,
                        current_l0,
                        current_l1,
                        allow_shrink=allow_shrink,
                        allowed_revoked_bullets=allowed_revoked,
                    )
                    l1_meta, _ = _parse_markdown(current_l1)
                    statuses = l1_meta.get("trimemory_task_groups") or l1_meta.get("agent_memory_task_groups", {})
                    changed_groups = _compute_changed_groups(
                        current_l1, new_l1_preview, statuses if isinstance(statuses, dict) else {}
                    )
                    l0_diff = "".join(
                        difflib.unified_diff(
                            current_l0.splitlines(keepends=True),
                            patch.updated_l0_summary.splitlines(keepends=True),
                            fromfile="before/summary_shared.md",
                            tofile="after/summary_shared.md",
                        )
                    )
                    l1_diff = "".join(
                        difflib.unified_diff(
                            current_l1.splitlines(keepends=True),
                            new_l1_preview.splitlines(keepends=True),
                            fromfile="before/MEMORY.md",
                            tofile="after/MEMORY.md",
                        )
                    )
                    preview_synced = (
                        sync_instruction_targets(
                            l0_summary=patch.updated_l0_summary,
                            l0_by_view=preview_views,
                            targets=eff_cfg.instruction_targets,
                            memory_home=home,
                            dry_run=True,
                            target_views=eff_cfg.target_views,
                        )
                        if sync_targets
                        else []
                    )
                    return _finish_return(
                        {
                            "status": "dry_run",
                            "dirty_count": dirty_count,
                            "processed_count": len(dirty),
                            "changelog": patch.changelog,
                            "l0_diff": l0_diff,
                            "l1_diff": l1_diff,
                            "changed_groups": changed_groups,
                            "synced_targets": preview_synced,
                        }
                    )

                with state.lock("consolidate", timeout=10.0):
                    with state.lock("state"):
                        if _check_dirty_privacy(state, engine, dirty, eff_cfg):
                            return _finish_return(
                                {
                                    "status": "skipped_privacy_changed",
                                    "dirty_count": engine.count_dirty_records(),
                                    "processed_count": total_processed,
                                }
                            )
                        doc_mutated = (
                            _text_sha256(engine.read_l0_summary()) != baseline_l0_sha
                            or _text_sha256(engine.read_l1_handbook()) != baseline_l1_sha
                            or _views_sha256(engine.read_l0_views()) != baseline_views_sha
                        )
                        cur_pending_ids = {p["id"] for p in engine.pending_consolidations()}
                        pipeline_mutated = (cur_pending_ids != baseline_pending_ids) or (
                            _consolidation_state_stamp(home) != baseline_cs_sha
                        )
                        records_mutated = False
                        for did, prev_updated in baseline_dirty_versions.items():
                            cur = engine.get_record(did)
                            if (
                                cur is None
                                or cur.is_active != 1
                                or cur.clean_status != "active"
                                or not (cur.consolidated_at is None or cur.updated_at > cur.consolidated_at)
                                or cur.updated_at != prev_updated
                            ):
                                records_mutated = True
                                break
                        if not records_mutated:
                            for sid, prev_updated in baseline_superseded_versions.items():
                                cur = engine.get_record(sid)
                                if cur is None or cur.is_active != 1 or cur.updated_at != prev_updated:
                                    records_mutated = True
                                    break
                        mutated = doc_mutated or pipeline_mutated or records_mutated
                        if mutated:
                            if max_conflict_retries is not None:
                                retry_cap = max(0, int(max_conflict_retries))
                            elif provider_override is None or pipeline_mutated or records_mutated:
                                retry_cap = 1
                            else:
                                retry_cap = 0
                            if conflict_attempt < retry_cap:
                                conflict_attempt += 1
                                continue
                            return _finish_return(
                                {
                                    "status": "aborted_concurrent_modification",
                                    "dirty_count": engine.count_dirty_records(),
                                    "processed_count": total_processed,
                                }
                            )
                        applied = engine.apply_consolidation_patch(
                            patch,
                            allow_shrink=allow_shrink,
                            allowed_revoked_bullets=allowed_revoked,
                            pending_superseded_ids=sorted(superseded_ids),
                            pending_sync=sync_targets,
                        )
                    followup = finish_pending_consolidations(engine, state, eff_cfg, sync_targets=sync_targets)
                    last_synced = followup["synced_targets"]
                    last_applied = applied
                    total_processed += len(dirty)
                    if patch.changelog.strip():
                        changelogs.append(patch.changelog.strip())
                    if compact_clean is not None:
                        l1_meta_after, _ = _parse_markdown(engine.read_l1_handbook())
                        statuses_after = l1_meta_after.get("trimemory_task_groups") or l1_meta_after.get("agent_memory_task_groups", {})
                        compacted_titles = [
                            item["title"]
                            for item in _compute_changed_groups(
                                current_l1,
                                engine.read_l1_handbook(),
                                statuses_after if isinstance(statuses_after, dict) else {},
                            )
                            if item["action"] in ("added", "updated")
                        ]
                    break

            if stop_batches or compact_clean is not None or allow_shrink or engine.count_dirty_records() == 0:
                break
    except Exception as exc:
        if not dry_run:
            dur = int(round((time.perf_counter() - t0) * 1000))
            _record_pipeline_run_summary(
                state,
                "consolidate",
                {
                    "status": "error",
                    "error": str(exc)[:320],
                    "error_type": type(exc).__name__,
                    "dirty_count": initial_dirty_count if initial_dirty_count is not None else 0,
                    "processed_count": total_processed,
                    "compact_group": compact_clean or "",
                    "duration_ms": dur,
                    "timestamp": _iso_now(),
                },
                fsync_fallback=True,
            )
        raise

    result_payload: dict[str, Any] = {
        "status": "ok",
        "dirty_count": initial_dirty_count or 0,
        "processed_count": total_processed,
        "changelog": " | ".join(changelogs) if changelogs else "",
        "applied": last_applied,
        "synced_targets": last_synced,
    }
    if compact_clean is not None:
        result_payload["compacted_group"] = compact_clean
        result_payload["replacement_groups"] = compacted_titles
    return _finish_return(result_payload)

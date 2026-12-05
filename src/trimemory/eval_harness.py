from __future__ import annotations

__doc__ = """Zero-side-effect offline replay & consolidation evaluation harness in temporary sandboxes."""

from dataclasses import replace
import json
import math
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time
from typing import Any
from urllib.request import pathname2url

from .config import AppConfig, load_config, resolve_memory_home
from .hierarchy import clean_group_narrative, parse_l1_groups
from .models import SafetyGateError
from .pipelines.async_pipeline import run_consolidate
from .providers import LLMProvider
from .rules import extract_static_host_rules, loose_bullet_key, section_rule_blocks
from .storage import StorageEngine
from .storage.engine import _parse_markdown
from .storage.state import StateManager, resolve_record_session
from .sync_targets import infer_target_view, sync_instruction_targets


def _copy_tree_if_exists(src: Path, dst: Path, *, ignore_names: set[str] | None = None) -> None:
    if not src.is_dir():
        return
    skip = ignore_names or set()
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name in skip or item.is_symlink():
            continue
        target = dst / item.name
        if item.is_dir():
            _copy_tree_if_exists(item, target, ignore_names=skip)
        elif item.is_file():
            shutil.copy2(item, target)


def _apply_backup_stamp(src_home: Path, sandbox_home: Path, stamp: str) -> list[str]:
    backup_dir = src_home / "index" / ".backups"
    if not backup_dir.is_dir():
        raise ValueError(f"Backup directory does not exist: {backup_dir}")

    restored: list[str] = []
    idx_dir = sandbox_home / "index"
    kb_dir = sandbox_home / "knowledge_base"
    idx_dir.mkdir(parents=True, exist_ok=True)
    kb_dir.mkdir(parents=True, exist_ok=True)

    l1_bak = backup_dir / f"memory.{stamp}.bak.md"
    if l1_bak.is_file():
        text = l1_bak.read_text(encoding="utf-8")
        (kb_dir / "memory.md").write_text(text, encoding="utf-8")
        restored.append(l1_bak.name)

    l0_bak = backup_dir / f"memory_summary.{stamp}.bak.md"
    if l0_bak.is_file():
        text = l0_bak.read_text(encoding="utf-8")
        (idx_dir / "memory_summary.md").write_text(text, encoding="utf-8")
        (idx_dir / "summary_shared.md").write_text(text, encoding="utf-8")
        restored.append(l0_bak.name)

    for fname in (
        "summary_shared.md",
        "summary_agy.md",
        "summary_codex.md",
        "agy_only_rules.json",
        "codex_only_rules.json",
    ):
        cand = backup_dir / f"{fname}.{stamp}.bak"
        if cand.is_file():
            text = cand.read_text(encoding="utf-8")
            (idx_dir / fname).write_text(text, encoding="utf-8")
            if fname == "summary_shared.md":
                (idx_dir / "memory_summary.md").write_text(text, encoding="utf-8")
            restored.append(cand.name)

    if not restored:
        raise ValueError(f"Backup stamp not found: {stamp}")
    return restored


def _clone_sqlite_snapshot(src_db: Path, dst_db: Path) -> None:
    if not src_db.is_file():
        return
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    uri = "file:" + pathname2url(str(src_db)) + "?mode=ro"
    src_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(uri, uri=True)
        dst_conn = sqlite3.connect(str(dst_db))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    except sqlite3.OperationalError:
        shutil.copy2(src_db, dst_db)
        for suffix in ("-wal", "-shm"):
            sidecar = src_db.with_name(src_db.name + suffix)
            if sidecar.is_file():
                shutil.copy2(sidecar, dst_db.with_name(dst_db.name + suffix))
    finally:
        if src_conn is not None:
            src_conn.close()


def _count_host_rule_leaks(l0_views: dict[str, str], static_rules: list[str], baseline_l0_views: dict[str, str]) -> int:
    if not static_rules:
        return 0
    static_loose = {loose_bullet_key(r) for r in static_rules if loose_bullet_key(r)}
    if not static_loose:
        return 0
    baseline_loose = {
        loose_bullet_key(blk)
        for doc in baseline_l0_views.values()
        for heading in ("User preferences", "General Tips")
        for blk in section_rule_blocks(doc, heading)
        if loose_bullet_key(blk)
    }
    after_loose = {
        loose_bullet_key(blk)
        for doc in l0_views.values()
        for heading in ("User preferences", "General Tips")
        for blk in section_rule_blocks(doc, heading)
        if loose_bullet_key(blk)
    }
    newly_added = after_loose - baseline_loose
    leaked = 0
    for rule_key in newly_added:
        if any(rule_key == sk or rule_key in sk or sk in rule_key for sk in static_loose):
            leaked += 1
    return leaked


def run_offline_eval(
    cfg: AppConfig | None = None,
    *,
    memory_home: str | Path | None = None,
    backup_stamp: str | None = None,
    sample_limit: int = 3,
    provider_override: LLMProvider | None = None,
) -> dict[str, Any]:
    """Run zero-side-effect consolidation evaluation inside an isolated TemporaryDirectory sandbox."""
    if isinstance(cfg, (str, Path)) and memory_home is None:
        memory_home = cfg
        cfg = None

    src_home = resolve_memory_home(memory_home or getattr(cfg, "memory_home", None))
    src_cfg = cfg or load_config(src_home)
    eff_limit = max(1, int(sample_limit))

    with tempfile.TemporaryDirectory(prefix="trimemory-eval-") as tmp_str:
        sandbox_root = Path(tmp_str)
        sandbox_home = sandbox_root / "memory"
        sandbox_targets_dir = sandbox_root / "targets"
        sandbox_home.mkdir(parents=True, exist_ok=True)
        sandbox_targets_dir.mkdir(parents=True, exist_ok=True)

        _copy_tree_if_exists(src_home / "index", sandbox_home / "index", ignore_names={".backups"})
        _copy_tree_if_exists(src_home / "knowledge_base", sandbox_home / "knowledge_base")
        _copy_tree_if_exists(src_home / "notes", sandbox_home / "notes")
        _copy_tree_if_exists(src_home / "rollouts", sandbox_home / "rollouts")
        _copy_tree_if_exists(src_home / "runbooks", sandbox_home / "runbooks")
        _clone_sqlite_snapshot(src_home / "storage" / "memory.sqlite", sandbox_home / "storage" / "memory.sqlite")

        src_sessions: list[dict[str, Any]] = []
        ignored_keys: set[str] = set()
        if (src_home / "sync" / "state.json").is_file():
            try:
                src_sessions = StateManager(src_home, read_only=True).list_sessions()
                ignored_keys = {
                    str(entry.get("session_key") or "")
                    for entry in src_sessions
                    if isinstance(entry, dict) and entry.get("ignored") and entry.get("session_key")
                }
            except (OSError, ValueError, TypeError):
                src_sessions = []
                ignored_keys = set()

        restored_files: list[str] = []
        if backup_stamp and backup_stamp.strip():
            restored_files = _apply_backup_stamp(src_home, sandbox_home, backup_stamp.strip())

        sandbox_targets: list[str] = []
        sandbox_target_views: dict[str, str] = {}
        for idx, orig_target in enumerate(src_cfg.instruction_targets):
            orig_path = Path(orig_target).expanduser()
            view = infer_target_view(orig_target, src_cfg.target_views)
            sb_target = sandbox_targets_dir / f"{idx}_{view}_{orig_path.name or 'AGENTS.md'}"
            if orig_path.is_file():
                sb_target.write_text(orig_path.read_text(encoding="utf-8"), encoding="utf-8")
            else:
                sb_target.write_text("", encoding="utf-8")
            sandbox_targets.append(str(sb_target))
            sandbox_target_views[str(sb_target)] = view

        sandbox_ingest = replace(
            src_cfg.ingest,
            agy_brain_dir=str(sandbox_root / "isolated_agy_brain"),
            codex_home_dir=str(sandbox_root / "isolated_codex_home"),
        )
        sandbox_cfg = replace(
            src_cfg,
            ingest=sandbox_ingest,
            instruction_targets=sandbox_targets,
            target_views=sandbox_target_views,
        )
        static_rules = extract_static_host_rules(sandbox_targets)

        engine = StorageEngine(memory_home=sandbox_home)
        engine.ensure_seed_files()

        # Select up to `eff_limit` non-ignored active records as evaluation dirty samples inside the sandbox.
        all_active: list[Any] = []
        while True:
            page = engine.list_records(status="active", limit=250, offset=len(all_active))
            all_active.extend(page)
            if len(page) < 250:
                break

        def _is_record_ignored(rec: Any) -> bool:
            if rec.id in ignored_keys or rec.id.split("@", 1)[0] in ignored_keys:
                return True
            matched = resolve_record_session(rec, src_sessions, src_home)
            return bool(matched and matched.get("ignored"))

        ignored_record_ids = {r.id for r in all_active if _is_record_ignored(r)}
        eligible = [
            r
            for r in all_active
            if r.category != "task_group" and r.id not in ignored_record_ids
        ]
        dirty_now = [r for r in eligible if r.consolidated_at is None or r.updated_at > r.consolidated_at]
        if dirty_now:
            chosen = sorted(dirty_now, key=lambda r: (r.updated_at, r.id), reverse=True)[:eff_limit]
        else:
            chosen = sorted(eligible, key=lambda r: (r.updated_at, r.id), reverse=True)[:eff_limit]
        chosen_ids = {r.id for r in chosen}

        now_ts = int(time.time())
        with engine._connect() as conn:
            for r in all_active:
                if r.id in ignored_record_ids:
                    # Scrub any deferred-purge ignored record inside the sandbox so it can never leak to LLM or read host logs.
                    conn.execute(
                        "UPDATE memories SET is_active=0, clean_status='ignored', consolidated_at=?, transcript_path='' WHERE id=?",
                        (max(now_ts, r.updated_at), r.id),
                    )
                elif r.id in chosen_ids:
                    # Detach host transcript path inside isolated sandbox so missing historical logs don't block eval.
                    conn.execute("UPDATE memories SET consolidated_at=NULL, transcript_path='' WHERE id=?", (r.id,))
                elif r.consolidated_at is None or r.updated_at > r.consolidated_at or r.transcript_path:
                    conn.execute(
                        "UPDATE memories SET consolidated_at=?, transcript_path='' WHERE id=?",
                        (max(now_ts, r.updated_at), r.id),
                    )
            conn.commit()

        before_l0 = engine.read_l0_summary()
        before_views = engine.read_l0_views()
        before_l1 = engine.read_l1_handbook()
        l1_meta_before, _ = _parse_markdown(before_l1)
        statuses_before = l1_meta_before.get("trimemory_task_groups") or l1_meta_before.get("agent_memory_task_groups", {})
        before_groups = {
            g.title: len(clean_group_narrative(g))
            for g in parse_l1_groups(before_l1, statuses_before if isinstance(statuses_before, dict) else {})
            if g.is_active
        }

        before_sync = sync_instruction_targets(
            l0_summary=before_l0,
            l0_by_view=before_views,
            targets=sandbox_targets,
            memory_home=sandbox_home,
            dry_run=True,
            target_views=sandbox_target_views,
        )
        bytes_before = {
            sandbox_target_views.get(item["target"], item["target"]): int(item.get("expanded_bytes", 0))
            for item in before_sync
        }

        t0 = time.perf_counter()
        gate_passed = False
        gate_error: str | None = None
        changelog = ""
        try:
            cons_res = run_consolidate(
                sandbox_cfg,
                memory_home=sandbox_home,
                if_dirty=False,
                sync_targets=True,
                dry_run=False,
                max_batches=1,
                provider_override=provider_override,
            )
            gate_passed = cons_res.get("status") == "ok"
            changelog = str(cons_res.get("changelog") or "")
            if not gate_passed:
                gate_error = str(cons_res.get("status") or "consolidation_not_ok")
        except SafetyGateError as exc:
            gate_passed = False
            gate_error = str(exc)
        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))

        after_l0 = engine.read_l0_summary()
        after_views = engine.read_l0_views()
        after_l1 = engine.read_l1_handbook()
        l1_meta_after, _ = _parse_markdown(after_l1)
        statuses_after = l1_meta_after.get("trimemory_task_groups") or l1_meta_after.get("agent_memory_task_groups", {})
        after_groups = {
            g.title.casefold(): len(clean_group_narrative(g))
            for g in parse_l1_groups(after_l1, statuses_after if isinstance(statuses_after, dict) else {})
            if g.is_active
        }

        retention_ratios: dict[str, float] = {}
        for title, b_len in before_groups.items():
            a_len = after_groups.get(title.casefold(), 0)
            retention_ratios[title] = round(a_len / b_len, 4) if b_len > 0 else (1.0 if a_len == 0 else float(a_len))

        after_sync = sync_instruction_targets(
            l0_summary=after_l0,
            l0_by_view=after_views,
            targets=sandbox_targets,
            memory_home=sandbox_home,
            dry_run=True,
            target_views=sandbox_target_views,
        )
        bytes_after = {
            sandbox_target_views.get(item["target"], item["target"]): int(item.get("expanded_bytes", 0))
            for item in after_sync
        }
        bytes_delta = {
            key: bytes_after.get(key, 0) - bytes_before.get(key, 0)
            for key in dict.fromkeys([*bytes_before.keys(), *bytes_after.keys()])
        }
        leak_count = _count_host_rule_leaks(after_views, static_rules, before_views)

        return {
            "status": "ok",
            "gate_passed": gate_passed,
            "gate_error": gate_error,
            "backup_stamp": backup_stamp,
            "restored_snapshot_files": restored_files,
            "sample_count": len(chosen),
            "sample_ids": [r.id for r in chosen],
            "elapsed_ms": elapsed_ms,
            "narrative_retention_ratios": retention_ratios,
            "l0_expanded_bytes_before": bytes_before,
            "l0_expanded_bytes_after": bytes_after,
            "l0_expanded_bytes_delta": bytes_delta,
            "host_rule_leak_count": leak_count,
            "changelog": changelog,
        }


def _percentile_ms(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    idx = int(math.ceil(pct * len(ordered))) - 1
    idx = max(0, min(len(ordered) - 1, idx))
    return round(ordered[idx], 2)


def _auto_build_search_queries(records: list[Any], *, sample_limit: int = 30) -> list[dict[str, Any]]:
    """Deterministically generate realistic self-check search queries from active records."""
    eligible = [
        r
        for r in records
        if r.is_active == 1
        and r.clean_status == "active"
        and r.category in ("rollout", "troubleshooting", "note", "runbook", "task_group")
        and (r.title or "").strip()
    ]
    # Prefer high-recall records first, then most recently updated, for deterministic high-signal coverage.
    ordered = sorted(
        eligible,
        key=lambda r: (int(r.recall_count or 0), int(r.updated_at or 0), r.id),
        reverse=True,
    )[: max(1, int(sample_limit))]

    stop = frozenset(
        "the and for with from into that this user fixed fix add update sync audit check test "
        "rollout note summary memory local agent".split()
    )
    queries: list[dict[str, Any]] = []
    for rec in ordered:
        title_clean = re.sub(r"[`*_#\[\]()（）【】《》:：,，。、/\\|—–-]+", " ", rec.title or "").strip()
        # Extract up to 3 distinctive terms (ASCII tokens >= 3 chars or CJK phrases >= 2 chars).
        tokens: list[str] = []
        for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9._+-]{2,}|[\u4e00-\u9fff]{2,6}", title_clean):
            low = tok.casefold()
            if low in stop or low in {t.casefold() for t in tokens}:
                continue
            tokens.append(tok)
            if len(tokens) >= 3:
                break
        if len(tokens) < 2 and rec.slug:
            for part in re.split(r"[-_]+", rec.slug):
                if len(part) >= 3 and part.casefold() not in stop and part.casefold() not in {t.casefold() for t in tokens}:
                    tokens.append(part)
                    if len(tokens) >= 3:
                        break
        if not tokens:
            continue
        for_agent = ""
        if rec.applicability == "agy_only":
            for_agent = "agy"
        elif rec.applicability == "codex_only":
            for_agent = "codex"
        queries.append({
            "query": " ".join(tokens[:3]),
            "expected_ids": [rec.id],
            "expected_slugs": [rec.slug] if rec.slug else [],
            "workspace": rec.workspace or "",
            "for_agent": for_agent,
            "source_title": rec.title,
            "source_category": rec.category,
        })
    return queries


def run_search_eval(
    memory_home: str | Path | None = None,
    *,
    queries_file: str | Path | None = None,
    queries: list[dict[str, Any]] | None = None,
    top_k: int = 5,
    sample_limit: int = 30,
) -> dict[str, Any]:
    """Zero-model read-only search recall evaluation (Recall@1, Recall@K, MRR, latency)."""
    src_home = resolve_memory_home(memory_home)
    eff_k = max(1, int(top_k))
    engine = StorageEngine(memory_home=src_home, read_only=True)

    eval_cases: list[dict[str, Any]]
    eval_mode = "auto_synthetic"
    if queries is not None:
        eval_cases = [dict(item) for item in queries if isinstance(item, dict) and str(item.get("query") or "").strip()]
        eval_mode = "custom_golden"
    elif queries_file:
        qpath = Path(queries_file).expanduser()
        raw_loaded = json.loads(qpath.read_text(encoding="utf-8"))
        if isinstance(raw_loaded, dict) and isinstance(raw_loaded.get("queries"), list):
            raw_list = raw_loaded["queries"]
        elif isinstance(raw_loaded, list):
            raw_list = raw_loaded
        else:
            raise ValueError("queries file must contain a JSON array or {'queries': [...]}")
        eval_cases = [dict(item) for item in raw_list if isinstance(item, dict) and str(item.get("query") or "").strip()]
        eval_mode = "custom_golden"
    else:
        all_active: list[Any] = []
        while True:
            page = engine.list_records(status="active", limit=250, offset=len(all_active))
            all_active.extend(page)
            if len(page) < 250:
                break
        eval_cases = _auto_build_search_queries(all_active, sample_limit=sample_limit)

    hits_at_1 = 0
    hits_at_k = 0
    rr_sum = 0.0
    latencies_ms: list[float] = []
    misses: list[dict[str, Any]] = []

    for case in eval_cases:
        q_text = str(case.get("query") or "").strip()
        exp_ids = {str(x).strip() for x in (case.get("expected_ids") or []) if str(x).strip()}
        exp_slugs = {str(x).strip() for x in (case.get("expected_slugs") or []) if str(x).strip()}
        if not q_text or (not exp_ids and not exp_slugs):
            continue
        t0 = time.perf_counter()
        results = engine.search(
            q_text,
            source_agent=str(case.get("source_agent") or ""),
            category=str(case.get("category") or ""),
            workspace=str(case.get("workspace") or ""),
            for_agent=str(case.get("for_agent") or ""),
            applicability=str(case.get("applicability") or ""),
            limit=eff_k,
        )
        lat_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(lat_ms)

        found_rank = 0
        for rank, rec in enumerate(results, 1):
            if rec.id in exp_ids or (rec.slug and rec.slug in exp_slugs):
                found_rank = rank
                break
        if found_rank == 1:
            hits_at_1 += 1
        if found_rank > 0:
            hits_at_k += 1
            rr_sum += 1.0 / float(found_rank)
        else:
            misses.append({
                "query": q_text,
                "expected_ids": sorted(exp_ids),
                "expected_slugs": sorted(exp_slugs),
                "source_title": str(case.get("source_title") or ""),
                "top_returned": [{"id": r.id, "slug": r.slug, "title": r.title} for r in results[:3]],
            })

    total = len(latencies_ms)
    return {
        "status": "ok",
        "mode": eval_mode,
        "top_k": eff_k,
        "query_count": total,
        "hits_at_1": hits_at_1,
        "hits_at_k": hits_at_k,
        "recall_at_1": round(hits_at_1 / total, 4) if total else 0.0,
        "recall_at_k": round(hits_at_k / total, 4) if total else 0.0,
        "mrr": round(rr_sum / total, 4) if total else 0.0,
        "avg_ms": round(sum(latencies_ms) / total, 2) if total else 0.0,
        "p50_ms": _percentile_ms(latencies_ms, 0.50),
        "p95_ms": _percentile_ms(latencies_ms, 0.95),
        "miss_count": len(misses),
        "misses": misses[:15],
    }


def run_compare_eval(
    cfg: AppConfig | None = None,
    *,
    memory_home: str | Path | None = None,
    compare_model: str,
    compare_effort: str = "",
    backup_stamp: str | None = None,
    sample_limit: int = 3,
    baseline_provider_override: LLMProvider | None = None,
    candidate_provider_override: LLMProvider | None = None,
) -> dict[str, Any]:
    """Run side-by-side consolidation eval comparing current stage2_provider vs a candidate model."""
    src_home = resolve_memory_home(memory_home or getattr(cfg, "memory_home", None))
    base_cfg = cfg or load_config(src_home)
    cand_model = (compare_model or "").strip()
    if not cand_model:
        raise ValueError("compare_model is required")
    cand_p = replace(
        base_cfg.stage2_provider,
        model=cand_model,
        reasoning_effort=compare_effort.strip() if compare_effort.strip() else base_cfg.stage2_provider.reasoning_effort,
    )
    cand_cfg = replace(base_cfg, stage2_provider=cand_p)

    baseline_res = run_offline_eval(
        base_cfg,
        memory_home=src_home,
        backup_stamp=backup_stamp,
        sample_limit=sample_limit,
        provider_override=baseline_provider_override,
    )
    candidate_res = run_offline_eval(
        cand_cfg,
        memory_home=src_home,
        backup_stamp=backup_stamp,
        sample_limit=sample_limit,
        provider_override=candidate_provider_override,
    )
    return {
        "status": "ok",
        "baseline_model": base_cfg.stage2_provider.model,
        "baseline_effort": base_cfg.stage2_provider.reasoning_effort,
        "candidate_model": cand_cfg.stage2_provider.model,
        "candidate_effort": cand_cfg.stage2_provider.reasoning_effort,
        "baseline": baseline_res,
        "candidate": candidate_res,
        "comparison": {
            "elapsed_ms_delta": int(candidate_res.get("elapsed_ms", 0)) - int(baseline_res.get("elapsed_ms", 0)),
            "both_gates_passed": bool(baseline_res.get("gate_passed")) and bool(candidate_res.get("gate_passed")),
            "host_rule_leak_delta": int(candidate_res.get("host_rule_leak_count", 0)) - int(baseline_res.get("host_rule_leak_count", 0)),
        },
    }

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..config import load_config, resolve_memory_home
from ..hierarchy import resolve_superseded_records, workspaces_overlap
from ..models import MemoryRecord
from .async_pipeline import (
    _active_records,
    _record_from_result,
    _set_host_static_rules,
    _text_sha256,
    _views_sha256,
    finish_pending_consolidations,
)


class _FastIncrementalRuleProvider:
    def __init__(self, *, l0_shared: str, l0_views: dict[str, str], l1: str, slug: str):
        self._l0_shared = l0_shared
        self._l0_views = l0_views
        self._l1 = l1
        self._slug = slug

    def generate_structured(self, **_kwargs: Any) -> dict[str, Any]:
        return {
            "updated_l0_summary": self._l0_shared,
            "updated_l0_agy": self._l0_views.get("agy") or self._l0_shared,
            "updated_l0_codex": self._l0_views.get("codex") or self._l0_shared,
            "updated_l1_handbook": self._l1,
            "tips_list": [],
            "preferences_list": [],
            "host_duplicate_l0_rules": [],
            "demoted_l0_rules": [],
            "merged_l0_duplicates": [],
            "changelog": f"fast incremental global rule merge ({self._slug})",
        }


def _select_remember_candidates(
    instruction: str,
    workspace: str,
    records: list[MemoryRecord],
    *,
    limit: int = 20,
) -> list[dict[str, str]]:
    """Rank and cap active supersede candidates by token overlap and workspace affinity."""
    from ..strategies.three_tier import _rule_match_tokens

    eligible = [item for item in records if item.category not in ("rollout", "task_group")]
    if len(eligible) <= limit:
        return [
            {
                "id": item.id,
                "workspace": item.workspace,
                "applicability": item.applicability,
                "slug": item.slug,
                "category": item.category,
                "title": item.title,
                "summary": item.summary[:300],
            }
            for item in eligible
        ]
    q_tokens = _rule_match_tokens(instruction)
    inst_cf = instruction.casefold()
    ws_clean = (workspace or "").strip()

    def _rank_key(item: MemoryRecord) -> tuple[int, int, str]:
        doc_tokens = _rule_match_tokens(f"{item.slug} {item.title} {' '.join(item.tags)} {item.summary[:300]}")
        overlap = len(q_tokens & doc_tokens)
        exact = 0
        if item.id and item.id.casefold() in inst_cf:
            exact += 100
        elif item.slug and len(item.slug) >= 3 and item.slug.casefold() in inst_cf:
            exact += 60
        item_ws = (item.workspace or "").strip()
        if ws_clean and item_ws and workspaces_overlap(ws_clean, item_ws):
            ws_bonus = 2
        elif not ws_clean and not item_ws:
            ws_bonus = 1
        else:
            ws_bonus = 0
        return (exact + overlap * 3 + ws_bonus, int(item.updated_at or 0), item.id)

    ranked = sorted(eligible, key=_rank_key, reverse=True)[: max(1, limit)]
    return [
        {
            "id": item.id,
            "workspace": item.workspace,
            "applicability": item.applicability,
            "slug": item.slug,
            "category": item.category,
            "title": item.title,
            "summary": item.summary[:300],
        }
        for item in ranked
    ]


def _build_remember_l0_context(engine: Any, source_agent: str) -> str:
    if source_agent in ("agy", "codex"):
        return engine.read_l0_summary(source_agent)
    shared = engine.read_l0_summary("shared")
    extra_sections: list[str] = []
    for view_key, label in (("agy_only", "AGY-only"), ("codex_only", "Codex-only")):
        try:
            overlay = engine.get_rules(view_key)
        except Exception:
            overlay = {}
        items = [*overlay.get("preferences", []), *overlay.get("tips", [])]
        if items:
            extra_sections.append(f"### {label} Rules\n" + "\n".join("- " + str(r) for r in items))
    if not extra_sections:
        return shared
    sep = "\n\n" if shared.strip() else ""
    return shared.rstrip() + sep + "## Client-Specific Overlay Rules (Read-Only Reference for Revocation)\n" + "\n\n".join(extra_sections)


def run_remember(*, instruction: str, workspace: str = "", source_agent: str = "manual",
                 category: str = "", memory_home: str | Path | None = None,
                 sync_targets: bool = True, config: Any = None,
                 stage1_provider_override: Any = None, stage2_provider_override: Any = None) -> dict[str, Any]:
    if not instruction.strip():
        raise ValueError("instruction must not be empty")
    if category == "task_group":
        raise ValueError("task_group content is maintained by Stage-2")
    from ..adapters import sanitize_secrets
    from ..providers import create_provider
    from ..rules import bullet_key, resolve_revoked_bullets, section_rule_blocks
    from ..storage import StateManager, StorageEngine
    from ..strategies import get_strategy

    home = resolve_memory_home(memory_home)
    cfg = config or load_config(home)
    engine, state = StorageEngine(memory_home=home), StateManager(memory_home=home)
    # Finish a previously committed update before presenting candidates to Stage-1.
    with state.lock("consolidate", timeout=15.0):
        finish_pending_consolidations(engine, state, cfg, sync_targets=sync_targets)
    strategy = get_strategy(cfg.strategy)
    _set_host_static_rules(strategy, engine, cfg)
    provider1 = stage1_provider_override or create_provider(cfg.stage1_provider, memory_home=home)
    candidates = _select_remember_candidates(instruction, workspace, _active_records(engine), limit=20)
    existing_l0_ctx = _build_remember_l0_context(engine, source_agent)
    request = strategy.build_active_remember_request(instruction, workspace=workspace,
                                                     source_agent=source_agent,
                                                     existing_l0_summary=existing_l0_ctx,
                                                     active_candidates=candidates)
    raw = provider1.generate_structured(system_prompt=request.system_prompt,
                                        user_prompt=request.user_prompt,
                                        json_schema=request.json_schema,
                                        schema_name=request.schema_name,
                                        timeout_sec=cfg.stage1_provider.timeout_sec)
    result = strategy.parse_stage1_result(raw, default_workspace=workspace)
    if not result.should_retain:
        return {"status": "skipped_not_retained", "synced_targets": []}
    if not result.rollout_summary:
        result.rollout_summary = sanitize_secrets(instruction.strip())
    if not result.title:
        result.title = result.rollout_summary[:80]

    effective_cat = category or result.category or "preference"
    raw_sup_tokens = list(result.superseded_slugs)
    raw_revoked_tokens = list(result.revoked_rules)

    with state.lock("consolidate", timeout=15.0):
        finish_pending_consolidations(engine, state, cfg, sync_targets=sync_targets)
        record = _record_from_result(result, record_id="remember-" + uuid4().hex[:12],
                                     source_agent=source_agent, workspace=workspace,
                                     category=effective_cat)
        superseded_records = resolve_superseded_records(record, raw_sup_tokens, _active_records(engine))
        result.superseded_slugs = [item.id for item in superseded_records]
        current_l0 = engine.read_l0_summary()
        current_views = engine.read_l0_views()
        matching_rules = []
        for summary in current_views.values():
            resolved = resolve_revoked_bullets(summary, explicit=raw_revoked_tokens)
            matching_rules.extend(block for heading in ("General Tips", "User preferences")
                                  for block in section_rule_blocks(summary, heading)
                                  if bullet_key(block) in resolved)
        result.revoked_rules = list(dict.fromkeys(matching_rules))
        record.raw_memory = json.dumps(result.to_dict(), ensure_ascii=False)
        saved = engine.upsert_record(record, mark_consolidated=False)
        l1_handbook = engine.read_l1_handbook()
        has_project_supersede = any(bool((item.workspace or "").strip()) for item in superseded_records)
        can_fast_merge = (
            stage2_provider_override is None
            and result.scope == "global"
            and not (result.workspace or "").strip()
            and not has_project_supersede
            and effective_cat in ("preference", "tip")
            and bool(result.extracted_tips or result.extracted_preferences or result.revoked_rules or superseded_records)
        )
        if can_fast_merge:
            fast_provider = _FastIncrementalRuleProvider(
                l0_shared=current_l0, l0_views=current_views, l1=l1_handbook, slug=result.slug or saved.id
            )
            set_views = getattr(strategy, "set_l0_views", None)
            _set_host_static_rules(strategy, engine, cfg)
            if callable(set_views):
                set_views(current_views)
            patch = strategy.run_consolidation(provider=fast_provider, dirty_records=[saved],
                                               current_l0_summary=current_l0,
                                               current_l1_handbook=l1_handbook,
                                               mode="incremental_single", superseded_records=superseded_records,
                                               revoked_rules=result.revoked_rules)
            patch.processed_ids = [saved.id]
            engine.apply_consolidation_patch(patch,
                allowed_revoked_bullets=resolve_revoked_bullets(current_l0, superseded_records, result.revoked_rules),
                pending_superseded_ids=result.superseded_slugs, pending_sync=sync_targets)
            followup = finish_pending_consolidations(engine, state, cfg, sync_targets=sync_targets)
            saved_out = engine.get_record(saved.id) or saved
            return {
                "status": "ok",
                "record": saved_out.to_dict(),
                "superseded_count": followup["superseded_count"],
                "changelog": patch.changelog,
                "synced_targets": followup["synced_targets"],
            }

        baseline_l0_sha = _text_sha256(current_l0)
        baseline_l1_sha = _text_sha256(l1_handbook)
        baseline_views_sha = _views_sha256(current_views)
        baseline_pending_ids = {p["id"] for p in engine.pending_consolidations()}
        baseline_saved_updated = saved.updated_at
        baseline_sup_versions = {item.id: item.updated_at for item in superseded_records}

    provider2 = stage2_provider_override or create_provider(cfg.stage2_provider, memory_home=home)
    for attempt in range(2):
        if attempt > 0:
            with state.lock("consolidate", timeout=15.0):
                finish_pending_consolidations(engine, state, cfg, sync_targets=sync_targets)
                cur_saved = engine.get_record(saved.id)
                if cur_saved is None or cur_saved.is_active != 1 or cur_saved.clean_status != "active":
                    return {
                        "status": "aborted_concurrent_modification",
                        "record": saved.to_dict(),
                        "superseded_count": 0,
                        "changelog": "",
                        "synced_targets": [],
                    }
                if cur_saved.consolidated_at is not None and cur_saved.consolidated_at >= cur_saved.updated_at:
                    return {
                        "status": "ok",
                        "record": cur_saved.to_dict(),
                        "superseded_count": 0,
                        "changelog": "already consolidated concurrently",
                        "synced_targets": [],
                    }
                was_edited_concurrently = cur_saved.updated_at != baseline_saved_updated
                saved = cur_saved
                current_l0 = engine.read_l0_summary()
                l1_handbook = engine.read_l1_handbook()
                current_views = engine.read_l0_views()
                if was_edited_concurrently:
                    try:
                        edited_raw = json.loads(saved.raw_memory)
                    except (TypeError, ValueError):
                        edited_raw = None
                    cur_sup_tokens = (
                        [str(x) for x in edited_raw.get("superseded_slugs", []) if isinstance(x, str)]
                        if isinstance(edited_raw, dict) and isinstance(edited_raw.get("superseded_slugs"), list)
                        else raw_sup_tokens
                    )
                    cur_rev_tokens = (
                        [str(x) for x in edited_raw.get("revoked_rules", []) if isinstance(x, str)]
                        if isinstance(edited_raw, dict) and isinstance(edited_raw.get("revoked_rules"), list)
                        else raw_revoked_tokens
                    )
                    superseded_records = resolve_superseded_records(saved, cur_sup_tokens, _active_records(engine))
                    result.superseded_slugs = [item.id for item in superseded_records]
                    matching_rules = []
                    for summary in current_views.values():
                        resolved = resolve_revoked_bullets(summary, explicit=cur_rev_tokens)
                        matching_rules.extend(block for heading in ("General Tips", "User preferences")
                                              for block in section_rule_blocks(summary, heading)
                                              if bullet_key(block) in resolved)
                    result.revoked_rules = list(dict.fromkeys(matching_rules))
                else:
                    superseded_records = resolve_superseded_records(saved, raw_sup_tokens, _active_records(engine))
                    result.superseded_slugs = [item.id for item in superseded_records]
                    matching_rules = []
                    for summary in current_views.values():
                        resolved = resolve_revoked_bullets(summary, explicit=raw_revoked_tokens)
                        matching_rules.extend(block for heading in ("General Tips", "User preferences")
                                              for block in section_rule_blocks(summary, heading)
                                              if bullet_key(block) in resolved)
                    result.revoked_rules = list(dict.fromkeys(matching_rules))
                    saved.raw_memory = json.dumps(result.to_dict(), ensure_ascii=False)
                    saved = engine.upsert_record(saved, mark_consolidated=False)
                baseline_l0_sha = _text_sha256(current_l0)
                baseline_l1_sha = _text_sha256(l1_handbook)
                baseline_views_sha = _views_sha256(current_views)
                baseline_pending_ids = {p["id"] for p in engine.pending_consolidations()}
                baseline_saved_updated = saved.updated_at
                baseline_sup_versions = {item.id: item.updated_at for item in superseded_records}

        slow_strategy = get_strategy(cfg.strategy)
        _set_host_static_rules(slow_strategy, engine, cfg)
        set_views = getattr(slow_strategy, "set_l0_views", None)
        if callable(set_views):
            set_views(current_views)
        # Release consolidate lock during slow Stage-2 LLM call.
        patch = slow_strategy.run_consolidation(
            provider=provider2,
            dirty_records=[saved],
            current_l0_summary=current_l0,
            current_l1_handbook=l1_handbook,
            mode="incremental_single",
            superseded_records=superseded_records,
            revoked_rules=result.revoked_rules,
        )
        patch.processed_ids = [saved.id]

        with state.lock("consolidate", timeout=15.0):
            cur_saved = engine.get_record(saved.id)
            if (
                cur_saved is not None
                and cur_saved.is_active == 1
                and cur_saved.clean_status == "active"
                and cur_saved.consolidated_at is not None
                and cur_saved.consolidated_at >= cur_saved.updated_at
            ):
                return {
                    "status": "ok",
                    "record": cur_saved.to_dict(),
                    "superseded_count": 0,
                    "changelog": "already consolidated concurrently",
                    "synced_targets": [],
                }
            cur_pending_ids = {p["id"] for p in engine.pending_consolidations()}
            mutated = (
                _text_sha256(engine.read_l0_summary()) != baseline_l0_sha
                or _text_sha256(engine.read_l1_handbook()) != baseline_l1_sha
                or _views_sha256(engine.read_l0_views()) != baseline_views_sha
                or cur_pending_ids != baseline_pending_ids
                or cur_saved is None
                or cur_saved.is_active != 1
                or cur_saved.clean_status != "active"
                or cur_saved.updated_at != baseline_saved_updated
            )
            if not mutated:
                for sid, prev_upd in baseline_sup_versions.items():
                    s_cur = engine.get_record(sid)
                    if s_cur is None or s_cur.is_active != 1 or s_cur.updated_at != prev_upd:
                        mutated = True
                        break
            if mutated:
                if attempt == 0:
                    continue
                return {
                    "status": "aborted_concurrent_modification",
                    "record": (cur_saved or saved).to_dict(),
                    "superseded_count": 0,
                    "changelog": "",
                    "synced_targets": [],
                }
            engine.apply_consolidation_patch(
                patch,
                allowed_revoked_bullets=resolve_revoked_bullets(current_l0, superseded_records, result.revoked_rules),
                pending_superseded_ids=result.superseded_slugs,
                pending_sync=sync_targets,
            )
            followup = finish_pending_consolidations(engine, state, cfg, sync_targets=sync_targets)
            saved_out = engine.get_record(saved.id) or saved
            return {
                "status": "ok",
                "record": saved_out.to_dict(),
                "superseded_count": followup["superseded_count"],
                "changelog": patch.changelog,
                "synced_targets": followup["synced_targets"],
            }

    return {
        "status": "aborted_concurrent_modification",
        "record": saved.to_dict(),
        "superseded_count": 0,
        "changelog": "",
        "synced_targets": [],
    }


def run_promote_to_runbook(
    record_ids: list[str],
    *,
    slug: str = "",
    title: str = "",
    supersede_sources: bool = False,
    dry_run: bool = False,
    memory_home: str | Path | None = None,
    config: AppConfig | None = None,
    provider_override: Any = None,
) -> dict[str, Any]:
    """Promote one or more high-recall L2 records into a structured `runbooks/<slug>/SKILL.md`."""
    from ..hierarchy import (
        append_items_to_group_refs,
        match_task_group_for_record,
        parse_l0_applicability_hints,
        parse_l0_workspace_group_hints,
        parse_l1_groups,
        prune_or_repoint_l1_refs,
        render_record_ref_item,
    )
    from ..providers import create_provider
    from ..storage import StateManager, StorageEngine
    from ..storage.engine import _parse_markdown
    from ..storage.state import _atomic_text
    from ..strategies import get_strategy

    clean_ids = [str(x).strip() for x in (record_ids or []) if str(x).strip()]
    if not clean_ids:
        raise ValueError("At least one record ID or slug is required to promote")

    home = resolve_memory_home(memory_home)
    cfg = config or load_config(home)
    engine = StorageEngine(memory_home=home, read_only=dry_run)
    state = StateManager(memory_home=home, read_only=dry_run)
    if not dry_run:
        engine.ensure_seed_files()

    source_records: list[MemoryRecord] = []
    seen_ids: set[str] = set()
    for tok in clean_ids:
        rec = engine.get_record(tok)
        if rec is None:
            raise ValueError("memory not found: " + tok)
        if rec.id in seen_ids:
            continue
        if rec.is_active != 1 or rec.clean_status != "active":
            raise ValueError("cannot promote inactive record: " + rec.id)
        if rec.category in ("task_group", "runbook"):
            raise ValueError(f"cannot promote category '{rec.category}': {rec.id}")
        seen_ids.add(rec.id)
        source_records.append(rec)

    default_ws = next((r.workspace for r in source_records if (r.workspace or "").strip()), "")
    apps = {r.applicability for r in source_records if r.applicability in ("universal", "agy_only", "codex_only")}
    default_app = next(iter(apps)) if len(apps) == 1 else "universal"

    strategy = get_strategy(cfg.strategy)
    lang_setter = getattr(strategy, "set_language", None)
    if callable(lang_setter):
        lang_setter(getattr(cfg, "language", "auto"))
    build_req = getattr(strategy, "build_runbook_promotion_request", None)
    parse_res = getattr(strategy, "parse_runbook_promotion", None)
    if not callable(build_req) or not callable(parse_res):
        raise ValueError("Active strategy does not support runbook promotion: " + cfg.strategy)

    req = build_req(source_records, slug_hint=slug, title_hint=title)
    provider = provider_override or create_provider(cfg.stage2_provider, memory_home=None if dry_run else home)
    raw = provider.generate_structured(
        system_prompt=req.system_prompt,
        user_prompt=req.user_prompt,
        json_schema=req.json_schema,
        schema_name=req.schema_name,
    )
    promoted = parse_res(
        raw,
        default_workspace=default_ws,
        default_applicability=default_app,
        slug_override=slug,
        title_override=title,
    )

    cand_slug = promoted["slug"]
    target_rel = f"runbooks/{cand_slug}/SKILL.md"
    existing_same = (home / target_rel).exists()
    if existing_same:
        suffix = uuid4().hex[:6]
        cand_slug = f"{cand_slug}-{suffix}"
        target_rel = f"runbooks/{cand_slug}/SKILL.md"

    source_brief = [
        {"id": r.id, "slug": r.slug, "title": r.title, "category": r.category, "recall_count": r.recall_count}
        for r in source_records
    ]
    if dry_run:
        return {
            "status": "dry_run",
            "slug": cand_slug,
            "title": promoted["title"],
            "summary": promoted["summary"],
            "target_file": target_rel,
            "runbook_markdown": promoted["runbook_markdown"],
            "tags": promoted["tags"],
            "workspace": promoted["workspace"],
            "applicability": promoted["applicability"],
            "supersede_sources": bool(supersede_sources),
            "source_records": source_brief,
        }

    with state.lock("consolidate", timeout=15.0):
        now = int(time.time())
        rid = "runbook-" + cand_slug
        if engine.get_record(rid) is not None or (home / target_rel).exists():
            suffix = uuid4().hex[:6]
            cand_slug = f"{promoted['slug']}-{suffix}"
            target_rel = f"runbooks/{cand_slug}/SKILL.md"
            rid = "runbook-" + cand_slug

        body_md = promoted["runbook_markdown"].strip()
        # `_markdown()` prepends `# <title>\n\n`, so avoid duplicating an identical top-level H1.
        first_line, _, rest_md = body_md.partition("\n")
        if first_line.strip().startswith("# ") and first_line.strip()[2:].strip().casefold() == promoted["title"].casefold():
            body_md = rest_md.lstrip("\n")
        meta_raw = json.dumps(
            {
                "brief": promoted["summary"],
                "promoted_from": [r.id for r in source_records],
                "promoted_from_slugs": [r.slug for r in source_records],
            },
            ensure_ascii=False,
        )
        new_rec = MemoryRecord(
            id=rid,
            source_agent="stage2",
            slug=cand_slug,
            category="runbook",
            title=promoted["title"],
            workspace=promoted["workspace"],
            tags=list(dict.fromkeys([*promoted["tags"], "promoted-runbook"])),
            summary=body_md,
            raw_memory=meta_raw,
            source_file=target_rel,
            created_at=now,
            updated_at=now,
            consolidated_at=now,
            valid_from=now,
            is_active=1,
            clean_status="active",
            applicability=promoted["applicability"],
        )
        saved = engine.upsert_record(new_rec, mark_consolidated=True)

        # Attach new runbook to the matching L1 Task Group (and optionally repoint/archive superseded sources).
        attached_group: str | None = None
        superseded_count = 0
        from ..hierarchy import applicability_compatible
        all_active_records = _active_records(engine)
        active_slug_counts: dict[str, int] = {}
        for ar in all_active_records:
            if ar.category != "task_group" and ar.slug:
                active_slug_counts[ar.slug] = active_slug_counts.get(ar.slug, 0) + 1
        with engine._state.lock("storage", timeout=30), engine._state.lock("consolidation", timeout=30):
            old_l1 = engine.read_l1_handbook()
            if old_l1.strip():
                l1_meta, _ = _parse_markdown(old_l1)
                statuses = l1_meta.get("trimemory_task_groups") or l1_meta.get("agent_memory_task_groups", {})
                status_dict = statuses if isinstance(statuses, dict) else {}
                active_groups = [g for g in parse_l1_groups(old_l1, status_dict) if g.is_active]
                l0_shared = engine.read_l0_summary("shared")
                ws_hints = parse_l0_workspace_group_hints(l0_shared)
                app_hints = parse_l0_applicability_hints(l0_shared)

                strict_source_toks = {
                    tok
                    for r in source_records
                    for tok in (r.id, r.source_file or "", engine._canon_rel_file(r.source_file or ""))
                    if tok
                }
                sources_by_slug: dict[str, list[MemoryRecord]] = {}
                for r in source_records:
                    if r.slug:
                        sources_by_slug.setdefault(r.slug, []).append(r)

                def _item_matches_source(grp: Any, item: Any) -> bool:
                    auth = item.authoritative_token
                    canon = engine._canon_rel_file(auth)
                    if auth in strict_source_toks or canon in strict_source_toks:
                        return True
                    if item.is_file or auth not in sources_by_slug:
                        return False
                    eff_app = grp.applicability or app_hints.get(grp.title.casefold(), "") or "universal"
                    g_workspaces = [w for w in [grp.workspace, *ws_hints.get(grp.title.casefold(), [])] if w]
                    for sr in sources_by_slug[auth]:
                        if not applicability_compatible(sr.applicability, eff_app):
                            continue
                        if active_slug_counts.get(sr.slug, 0) == 1:
                            return True
                        if (sr.workspace or "").strip() and g_workspaces and any(
                            workspaces_overlap(sr.workspace, gw) for gw in g_workspaces
                        ):
                            return True
                    return False

                linked_groups = [
                    g for g in active_groups
                    if any(_item_matches_source(g, item) for item in g.ref_items)
                ]
                if linked_groups:
                    attached_group = linked_groups[0].title
                else:
                    attached_group = match_task_group_for_record(saved, active_groups, ws_hints, app_hints)

                new_ref = render_record_ref_item(saved)
                updated_l1 = old_l1
                if supersede_sources and linked_groups:
                    inv_by_grp: dict[str, set[str]] = {}
                    repoint_by_grp: dict[str, dict[str, Any]] = {}
                    for grp in linked_groups:
                        g_key = grp.title.casefold()
                        for item in grp.ref_items:
                            if _item_matches_source(grp, item):
                                auth = item.authoritative_token
                                inv_by_grp.setdefault(grp.title, set()).add(auth)
                                repoint_by_grp.setdefault(g_key, {})[auth] = new_ref
                    updated_l1, _, _ = prune_or_repoint_l1_refs(
                        updated_l1,
                        invalid_by_group=inv_by_grp,
                        repoint_by_group=repoint_by_grp,
                        group_statuses=status_dict,
                    )
                if attached_group:
                    updated_l1 = append_items_to_group_refs(updated_l1, {attached_group: [new_ref]})
                if updated_l1 != old_l1:
                    _atomic_text(home / "knowledge_base/memory.md", updated_l1)
                    with engine._connect() as conn:
                        engine._sync_task_groups(conn, updated_l1, now)
                        conn.commit()

        if supersede_sources:
            for src_r in source_records:
                if engine.archive_record(src_r.id, active=False) is not None:
                    superseded_count += 1

        return {
            "status": "ok",
            "record": saved.to_dict(),
            "attached_group": attached_group,
            "superseded_count": superseded_count,
            "source_records": source_brief,
        }

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from trimemory.adapters import sanitize_secrets
from trimemory.hierarchy import (
    L2RefItem,
    append_items_to_group_refs,
    append_rules_to_group_narratives,
    applicability_compatible,
    clean_group_narrative,
    match_task_group_for_auto_attach,
    match_task_group_for_record,
    match_unscoped_task_group,
    parse_l0_applicability_hints,
    parse_l0_workspace_group_hints,
    parse_l1_groups,
    prune_or_repoint_l1_refs,
    render_record_ref_item,
    workspaces_overlap,
    _ref_topic_stem,
    _topic_tokens,
)
from trimemory.models import MemoryRecord, ProviderError
from trimemory.rules import (
    bullet_key as _bullet_key,
    classify_l0_rule_priority,
    dedupe_l0_escaped_variants,
    loose_bullet_key,
    prefer_clean_rule_variant,
    remove_bullets,
    resolve_revoked_bullets,
    rule_overlap_ratio as _rule_overlap_ratio,
    section_bounds as _section_bounds,
    section_bullets,
    section_rule_blocks,
    split_rule_blocks,
)

_RULE_STOP_WORDS = frozenset("the and for with use not only must use default always never".split())


def _list_of_strings(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ProviderError("Invalid structured field: " + field)
    return [item.strip() for item in value if item.strip()]


def _merge_protected_section(
    old: str,
    proposed: str,
    heading: str,
    extra: list[str],
    revoked_keys: set[str] | None = None,
    allow_shrink: bool = False,
) -> str:
    revoked = revoked_keys or set()
    old_bounds = _section_bounds(old, heading)
    proposed_bounds = _section_bounds(proposed, heading)
    if allow_shrink and proposed_bounds:
        base = remove_bullets(proposed[proposed_bounds[0]:proposed_bounds[1]], revoked).rstrip()
    elif allow_shrink and extra:
        base = "## " + heading
    elif allow_shrink:
        return proposed
    elif old_bounds and revoked:
        base = remove_bullets(old[old_bounds[0]:old_bounds[1]], revoked).rstrip()
    elif old_bounds:
        base = old[old_bounds[0]:old_bounds[1]].rstrip()
    elif proposed_bounds:
        base = proposed[proposed_bounds[0]:proposed_bounds[1]].rstrip()
    elif extra:
        base = "## " + heading
    else:
        return proposed

    # Collapse any pre-existing escaped duplicates inside `base`, preferring cleaner unescaped text.
    base, _ = dedupe_l0_escaped_variants(base + "\n")
    base = base.rstrip()

    additions = section_rule_blocks(proposed, heading) if old_bounds else []
    additions += extra
    clean_candidates_by_lkey: dict[str, str] = {}
    for cand in additions:
        c_text = re.sub(r"^[ \t]*[-*+][ \t]+", "", sanitize_secrets(cand).strip())
        lk = loose_bullet_key(c_text)
        if lk:
            prev_c = clean_candidates_by_lkey.get(lk)
            clean_candidates_by_lkey[lk] = prefer_clean_rule_variant(prev_c, c_text) if prev_c else c_text

    # Upgrade any base rule whose loose_bullet_key matches a cleaner (unescaped) proposed variant.
    if clean_candidates_by_lkey:
        upgraded_blocks: list[str] = []
        any_upgraded = False
        for blk in section_rule_blocks(base, heading):
            lk = loose_bullet_key(blk)
            cand_clean = clean_candidates_by_lkey.get(lk)
            best_blk = prefer_clean_rule_variant(blk, cand_clean) if cand_clean else blk
            if best_blk != blk:
                any_upgraded = True
            upgraded_blocks.append(best_blk)
        if any_upgraded:
            lead_prefix, _ = split_rule_blocks(base)
            lead_clean = lead_prefix.rstrip("\n")
            base = (lead_clean if lead_clean else "## " + heading) + "\n" + "\n".join("- " + b for b in upgraded_blocks)

    existing = {_bullet_key(item) for item in section_rule_blocks(base, heading)}
    existing_loose = {loose_bullet_key(item) for item in section_rule_blocks(base, heading) if loose_bullet_key(item)}
    existing_first = {_bullet_key(item) for item in section_bullets(base, heading)}
    existing_first_loose = {loose_bullet_key(item) for item in section_bullets(base, heading) if loose_bullet_key(item)}
    old_blocks = section_rule_blocks(old, heading)
    revoked_loose = {
        loose_bullet_key(block) for block in old_blocks
        if _bullet_key(block) in revoked and not any(
            loose_bullet_key(other) == loose_bullet_key(block)
            and _bullet_key(other) not in revoked for other in old_blocks
        )
    }
    retired_first = {
        _bullet_key(block.split("\n", 1)[0]) for block in old_blocks
        if _bullet_key(block) in revoked and not any(
            _bullet_key(other.split("\n", 1)[0]) == _bullet_key(block.split("\n", 1)[0])
            and _bullet_key(other) not in revoked for other in old_blocks)
    }
    for item in additions:
        clean = re.sub(r"^[ \t]*[-*+][ \t]+", "", sanitize_secrets(item).strip())
        key = _bullet_key(clean.split("\n", 1)[0])
        full_key = _bullet_key(clean)
        lkey_first = loose_bullet_key(clean.split("\n", 1)[0])
        lkey_full = loose_bullet_key(clean)
        if (
            key
            and full_key not in existing
            and lkey_full not in existing_loose
            and full_key not in revoked
            and lkey_full not in revoked_loose
            and key not in retired_first
            and not ("\n" not in clean and (key in existing_first or lkey_first in existing_first_loose))
        ):
            base += "\n- " + clean
            existing.add(full_key)
            if lkey_full:
                existing_loose.add(lkey_full)
            existing_first.add(key)
            if lkey_first:
                existing_first_loose.add(lkey_first)
    if proposed_bounds:
        start, end = proposed_bounds
        return proposed[:start] + base + "\n\n" + proposed[end:].lstrip("\n")
    return proposed.rstrip() + ("\n\n" if proposed.strip() else "") + base + "\n"


def _verified_supersede_pairs(
    dirty_records: list[MemoryRecord] | None,
    superseded_records: list[MemoryRecord] | None,
) -> list[tuple[MemoryRecord, MemoryRecord]]:
    if not dirty_records or not superseded_records:
        return []
    sup_list = list(superseded_records)
    pairs: list[tuple[MemoryRecord, MemoryRecord]] = []
    seen_pair: set[tuple[str, str]] = set()
    for new_rec in dirty_records:
        try:
            raw = json.loads(new_rec.raw_memory)
        except (TypeError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        slugs = raw.get("superseded_slugs")
        if not isinstance(slugs, list):
            continue
        is_explicit = new_rec.id.startswith("remember-")
        allowed_scopes = ("universal", new_rec.applicability) if new_rec.applicability in ("agy_only", "codex_only") else None
        wanted = {s.strip() for s in slugs if isinstance(s, str) and s.strip()}
        if not wanted:
            continue
        for old_rec in sup_list:
            if old_rec.id == new_rec.id:
                continue
            if old_rec.id not in wanted and old_rec.slug not in wanted:
                continue
            if allowed_scopes is not None and old_rec.applicability not in allowed_scopes:
                continue
            if not is_explicit:
                if old_rec.category not in ("rollout", "troubleshooting", "note"):
                    continue
                if not (old_rec.workspace or "").strip() or not (new_rec.workspace or "").strip():
                    continue
                if not workspaces_overlap(old_rec.workspace, new_rec.workspace):
                    continue
                if new_rec.updated_at < old_rec.updated_at:
                    continue
            pkey = (old_rec.id, new_rec.id)
            if pkey not in seen_pair:
                seen_pair.add(pkey)
                pairs.append((old_rec, new_rec))
    # Drop any cyclic mutual edges while keeping acyclic chains (A -> B -> C).
    adj: dict[str, set[str]] = {}
    for old_rec, new_rec in pairs:
        adj.setdefault(old_rec.id, set()).add(new_rec.id)

    def _reaches(start: str, goal: str) -> bool:
        seen: set[str] = set()
        stack = [start]
        while stack:
            cur = stack.pop()
            if cur == goal:
                return True
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(adj.get(cur, ()))
        return False

    return [(old_r, new_r) for old_r, new_r in pairs if not _reaches(new_r.id, old_r.id)]


def _merged_group_hints(
    old_handbook: str,
    l0_summary: str,
    statuses: dict[str, Any],
) -> tuple[dict[str, list[str]], dict[str, str]]:
    ws_hints = parse_l0_workspace_group_hints(l0_summary)
    app_hints = parse_l0_applicability_hints(l0_summary)
    for g in parse_l1_groups(old_handbook, statuses):
        g_key = g.title.casefold()
        if g.workspace:
            bucket = ws_hints.setdefault(g_key, [])
            if g.workspace not in bucket:
                bucket.insert(0, g.workspace)
        if g.applicability:
            # Explicit metadata in the prior L1 handbook overrides L0 shorthand when Stage-2 omits tags.
            app_hints[g_key] = g.applicability
    return ws_hints, app_hints


def _preserve_group_l2_refs(
    old: str,
    proposed: str,
    superseded_records: list[MemoryRecord] | None = None,
    dirty_records: list[MemoryRecord] | None = None,
    l0_summary: str = "",
    skip_group_titles: set[str] | None = None,
) -> str:
    from ..storage.engine import _parse_markdown
    metadata, _ = _parse_markdown(old)
    statuses = metadata.get("trimemory_task_groups") if "trimemory_task_groups" in metadata else metadata.get("agent_memory_task_groups", {})
    if not isinstance(statuses, dict):
        statuses = {}
    sup_list = list(superseded_records or [])
    pairs = _verified_supersede_pairs(dirty_records, sup_list)
    direct_next: dict[str, list[MemoryRecord]] = {}
    for old_rec, new_rec in pairs:
        direct_next.setdefault(old_rec.id, []).append(new_rec)

    sup_ids = {r.id for r in sup_list}

    def _terminal_replacements(old_id: str) -> list[MemoryRecord]:
        terminals: list[MemoryRecord] = []
        seen_ids: set[str] = set()
        stack = list(direct_next.get(old_id, []))
        while stack:
            cand = stack.pop(0)
            if cand.id in seen_ids:
                continue
            seen_ids.add(cand.id)
            if cand.id in sup_ids and direct_next.get(cand.id):
                stack.extend(direct_next[cand.id])
            elif cand.id not in sup_ids:
                terminals.append(cand)
        return terminals

    surviving_dirty = [r for r in (dirty_records or []) if r.id not in sup_ids]

    # Never put bare `slug` in `global_invalid` because already-consolidated active records outside `dirty_records`
    # may legitimately share the same slug in another project. Only invalidate globally-unique IDs and file paths.
    global_invalid: set[str] = set()
    for r in sup_list:
        if r.id:
            global_invalid.add(r.id)
        if r.source_file:
            global_invalid.add(r.source_file)

    ws_hints, app_hints = _merged_group_hints(old, l0_summary, statuses)
    all_groups_for_scope = parse_l1_groups(old, statuses) + parse_l1_groups(proposed, statuses)
    dedup_active_groups = list({grp.title.casefold(): grp for grp in all_groups_for_scope if grp.is_active}.values())

    invalid_by_group: dict[str, set[str]] = {}
    repoint_by_group: dict[str, dict[str, L2RefItem]] = {}

    for g in all_groups_for_scope:
        g_key = g.title.casefold()
        eff_app = g.applicability or app_hints.get(g_key, "") or "universal"
        g_workspaces = ([g.workspace] if g.workspace else []) + [
            w for w in ws_hints.get(g_key, []) if w != g.workspace
        ]
        g_map = repoint_by_group.setdefault(g_key, {})
        g_inv = invalid_by_group.setdefault(g_key, set())

        for old_rec in sup_list:
            new_cands = [
                nr for nr in _terminal_replacements(old_rec.id)
                if applicability_compatible(nr.applicability, eff_app)
            ]
            chosen = render_record_ref_item(new_cands[0]) if len(new_cands) == 1 else None
            if chosen is not None:
                for tok in (old_rec.id, old_rec.source_file or ""):
                    if tok:
                        g_map[tok] = chosen
            # Bare slug invalidation/repointing requires unique group routing (including repo-leaf disambiguation
            # when multiple groups share a parent directory in L0), never touching sibling project groups.
            if old_rec.slug and applicability_compatible(old_rec.applicability, eff_app):
                old_ws = (old_rec.workspace or "").strip()
                if old_ws:
                    routed_title = match_task_group_for_record(old_rec, dedup_active_groups, ws_hints, app_hints)
                    scope_matches = bool(routed_title and routed_title.casefold() == g_key)
                else:
                    scope_matches = not g_workspaces
                if not scope_matches:
                    continue
                conflicting_surviving = any(
                    sr.slug == old_rec.slug
                    and (
                        (not old_ws and not (sr.workspace or "").strip())
                        or (
                            bool(old_ws)
                            and bool((sr.workspace or "").strip())
                            and (
                                workspaces_overlap(old_ws, sr.workspace)
                                or (
                                    (match_task_group_for_record(sr, dedup_active_groups, ws_hints, app_hints) or "").casefold()
                                    == g_key
                                )
                            )
                        )
                    )
                    for sr in surviving_dirty
                )
                if conflicting_surviving:
                    continue
                same_slug_sup = [
                    r for r in sup_list
                    if r.slug == old_rec.slug
                    and (
                        (not old_ws and not (r.workspace or "").strip())
                        or (
                            bool(old_ws)
                            and bool((r.workspace or "").strip())
                            and (match_task_group_for_record(r, dedup_active_groups, ws_hints, app_hints) or "").casefold() == g_key
                        )
                    )
                ]
                if len(same_slug_sup) == 1 and same_slug_sup[0].id == old_rec.id:
                    g_inv.add(old_rec.slug)
                    if chosen is not None:
                        g_map[old_rec.slug] = chosen

    if global_invalid or any(invalid_by_group.values()):
        proposed, _, _ = prune_or_repoint_l1_refs(
            proposed,
            invalid_by_group=invalid_by_group,
            global_invalid=global_invalid,
            repoint_by_group=repoint_by_group,
            group_statuses=statuses,
        )

    old_groups = [g for g in parse_l1_groups(old, statuses) if g.is_active and g.ref_items]
    if not old_groups:
        return proposed

    skip_keys = {t.strip().casefold() for t in (skip_group_titles or ()) if t and t.strip()}
    old_items_by_title: dict[str, list[L2RefItem]] = {}
    for g in old_groups:
        g_key = g.title.casefold()
        if g_key in skip_keys:
            continue
        bad_set = global_invalid | invalid_by_group.get(g_key, set())
        g_map = repoint_by_group.get(g_key, {})
        kept: list[L2RefItem] = []
        seen_auth: set[str] = set()
        for item in g.ref_items:
            auth = item.authoritative_token
            if auth in bad_set:
                replacement = g_map.get(auth)
                if replacement is not None and replacement.authoritative_token not in seen_auth:
                    kept.append(replacement)
                    seen_auth.add(replacement.authoritative_token)
                continue
            if auth not in seen_auth:
                kept.append(item)
                seen_auth.add(auth)
        if kept:
            old_items_by_title[g_key] = kept

    return append_items_to_group_refs(proposed, old_items_by_title)


def _attach_unlinked_dirty_records(
    handbook: str,
    l0_summary: str,
    dirty_records: list[MemoryRecord] | None,
    excluded_ids: set[str] | None = None,
    old_handbook: str = "",
) -> str:
    if not dirty_records or not handbook.strip():
        return handbook
    from ..storage.engine import _parse_markdown
    metadata, _ = _parse_markdown(handbook)
    statuses = metadata.get("trimemory_task_groups") if "trimemory_task_groups" in metadata else metadata.get("agent_memory_task_groups", {})
    status_dict = statuses if isinstance(statuses, dict) else {}
    active_groups = [g for g in parse_l1_groups(handbook, status_dict) if g.is_active]
    if not active_groups:
        return handbook

    skip_ids = excluded_ids or set()
    linked_auth = {
        item.authoritative_token
        for g in active_groups
        for item in g.ref_items
    }
    linked_all = {
        tok
        for g in active_groups
        for item in g.ref_items
        for tok in item.tokens
        if tok
    }
    ws_hints, app_hints = _merged_group_hints(old_handbook, l0_summary, status_dict)
    additions: dict[str, list[L2RefItem]] = {}
    for rec in dirty_records:
        if rec.id in skip_ids or not rec.is_active or rec.clean_status != "active":
            continue
        if rec.category not in ("rollout", "troubleshooting", "note", "runbook"):
            continue
        if rec.id in linked_auth or (rec.source_file and rec.source_file in linked_all):
            continue
        if (rec.workspace or "").strip():
            target_title = match_task_group_for_auto_attach(rec, active_groups, ws_hints, app_hints)
        else:
            target_title, _, _ = match_unscoped_task_group(rec, active_groups, ws_hints, app_hints)
        if not target_title:
            continue
        item = render_record_ref_item(rec)
        additions.setdefault(target_title, []).append(item)
        linked_auth.add(item.authoritative_token)
        linked_all.update(item.tokens)

    return append_items_to_group_refs(handbook, additions)


def _preserve_group_metadata_tags(old: str, proposed: str) -> str:
    """Re-insert `[workspace: ...]` / `[applicability: ...]` lines if an LLM rewrite omitted them on active groups."""
    from ..storage.engine import _parse_markdown
    metadata, _ = _parse_markdown(old)
    statuses = metadata.get("trimemory_task_groups") if "trimemory_task_groups" in metadata else metadata.get("agent_memory_task_groups", {})
    old_by_title = {
        g.title.casefold(): g
        for g in parse_l1_groups(old, statuses if isinstance(statuses, dict) else {})
        if g.is_active and (g.workspace or g.applicability)
    }
    if not old_by_title:
        return proposed
    proposed_groups = parse_l1_groups(proposed)
    if not proposed_groups:
        return proposed
    out: list[str] = []
    cursor = 0
    for grp in proposed_groups:
        out.append(proposed[cursor:grp.start])
        chunk = proposed[grp.start:grp.end]
        cursor = grp.end
        prior = old_by_title.get(grp.title.casefold())
        if prior:
            heading_line, sep_nl, body = chunk.partition("\n")
            missing_lines: list[str] = []
            if prior.workspace and not grp.workspace:
                missing_lines.append(f"[workspace: {prior.workspace}]")
            if prior.applicability and not grp.applicability:
                missing_lines.append(f"[applicability: {prior.applicability}]")
            if missing_lines:
                chunk = heading_line + (sep_nl or "\n") + "\n".join(missing_lines) + "\n" + body.lstrip("\n")
        out.append(chunk)
    out.append(proposed[cursor:])
    return "".join(out)


def _preserve_missing_groups(old: str, proposed: str) -> str:
    from ..storage.engine import _parse_markdown
    metadata, _ = _parse_markdown(old)
    statuses = metadata.get("trimemory_task_groups") if "trimemory_task_groups" in metadata else metadata.get("agent_memory_task_groups", {})
    if not isinstance(statuses, dict):
        statuses = {}
    old_groups = parse_l1_groups(old, statuses)
    proposed_names = {g.title.casefold() for g in parse_l1_groups(proposed)}
    for grp in old_groups:
        if not grp.is_active:
            continue
        name = grp.title.casefold()
        if name in proposed_names:
            continue
        proposed = proposed.rstrip() + "\n\n" + old[grp.start:grp.end].strip() + "\n"
        proposed_names.add(name)
    return proposed


def _candidate_record_rules(record: MemoryRecord, category: str, field: str) -> list[str]:
    try:
        data = json.loads(record.raw_memory)
    except (ValueError, TypeError):
        data = None
        is_json = False
    else:
        is_json = True
    if isinstance(data, dict):
        values = data.get(field, [])
        return [item for item in values if isinstance(item, str) and item.strip()] if isinstance(values, list) else []
    if is_json:
        return []
    if record.category == category and not record.workspace:
        value = record.summary.strip() or record.raw_memory.strip()
        return [value] if value else []
    return []


def _l1_section_context(
    handbook: str,
    l0: str,
    dirty: list[MemoryRecord],
    superseded: list[MemoryRecord],
) -> tuple[str, set[str], list[str]]:
    from ..storage.engine import _parse_markdown
    metadata, _ = _parse_markdown(handbook)
    statuses = metadata.get("trimemory_task_groups") if "trimemory_task_groups" in metadata else metadata.get("agent_memory_task_groups", {})
    groups = [g for g in parse_l1_groups(handbook, statuses) if g.is_active]
    ws_hints, app_hints = _merged_group_hints(handbook, l0, statuses)
    affected: set[str] = set()
    revoked: set[str] = set()
    explicit_old_ids = {old.id for old, new in _verified_supersede_pairs(dirty, superseded)
                        if new.id.startswith("remember-")}
    for record in [*dirty, *superseded]:
        route = match_task_group_for_record(record, groups, ws_hints, app_hints)
        record_tokens = _topic_tokens(record.slug, record.title, *record.tags)
        global_rule = record.category in ("preference", "tip") and not record.workspace.strip()
        for group in groups:
            key = group.title.casefold()
            if not applicability_compatible(record.applicability, group.applicability or app_hints.get(key, "universal")):
                continue
            refs = {item.authoritative_token for item in group.ref_items}
            domain = _topic_tokens(group.title, *(_ref_topic_stem(item.primary) for item in group.ref_items))
            workspaces = [group.workspace, *ws_hints.get(key, [])]
            compatible_ws = not record.workspace or any(ws and workspaces_overlap(ws, record.workspace) for ws in workspaces)
            referenced = bool(refs & {record.id, record.source_file or ""}) or (record.slug in refs and compatible_ws)
            topical = bool(record_tokens & domain) and compatible_ws and not global_rule
            if referenced or (not global_rule and route == group.title) or topical:
                affected.add(key)
                if referenced and record.id in explicit_old_ids:
                    revoked.add(group.title)
    directory = [{"title": g.title, "workspace": g.workspace or (ws_hints.get(g.title.casefold()) or [""])[0],
                  "applicability": g.applicability or app_hints.get(g.title.casefold(), "universal")} for g in groups]
    affected_groups = [g for g in groups if g.title.casefold() in affected]
    overloaded_notes: list[str] = []
    for grp in affected_groups:
        narr_len = len(clean_group_narrative(grp))
        if narr_len > 4000:
            min_keep = int(narr_len * 0.6)
            overloaded_notes.append(
                f"- `{grp.title}` 当前净正文 {narr_len} 字符（已超 4000 字）：常规归并须原样保留既有核心要点并仅增量合入新结论，输出净正文不得低于 {min_keep} 字符（严禁因 <=3000 字符一般建议而大幅删减撞门禁）。"
            )
    overload_banner = (
        "\n\n【重要守恒提示 · 既有超载章节禁止常规大幅删减】：\n" + "\n".join(overloaded_notes)
        if overloaded_notes
        else ""
    )
    originals = "\n\n".join(handbook[g.start:g.end] for g in affected_groups)
    return ("全量活跃 L1 章节目录（仅索引）：\n" + json.dumps(directory, ensure_ascii=False)
            + overload_banner
            + "\n\n受影响候选章节原文：\n" + originals), affected, sorted(revoked)


def _eligible_rule_record(record: MemoryRecord, applicability: str) -> bool:
    if applicability == "unknown" or record.applicability != applicability:
        return False
    try:
        data = json.loads(record.raw_memory)
    except (ValueError, TypeError):
        data = None
        is_json = False
    else:
        is_json = True
    if isinstance(data, dict):
        scope = data.get("scope", "project" if record.workspace and record.category in ("rollout", "troubleshooting") else "global")
        if scope != "global":
            return False
        if record.workspace and data.get("scope") != "global":
            return record.category in ("preference", "tip") and bool(
                _candidate_record_rules(record, "tip", "extracted_tips") or
                _candidate_record_rules(record, "preference", "extracted_preferences"))
        return True
    return not is_json and not record.workspace and record.category in ("preference", "tip")


def _record_rules(records: list[MemoryRecord], category: str, field: str,
                  applicability: str = "universal") -> list[str]:
    return [item for record in records if _eligible_rule_record(record, applicability)
            for item in _candidate_record_rules(record, category, field)]


def _excluded_rules(records: list[MemoryRecord], allowed: tuple[str, ...]) -> set[str]:
    result: set[str] = set()
    for record in records:
        if any(_eligible_rule_record(record, value) for value in allowed):
            candidates = {_bullet_key(item) for category, field in
                          (("tip", "extracted_tips"), ("preference", "extracted_preferences"))
                          for item in _candidate_record_rules(record, category, field)}
            if record.summary.strip() and _bullet_key(record.summary) not in candidates:
                result.add(_bullet_key(record.summary))
            continue
        if record.summary.strip():
            result.add(_bullet_key(record.summary))
        for category, field in (("tip", "extracted_tips"), ("preference", "extracted_preferences")):
            result.update(_bullet_key(item) for item in _candidate_record_rules(record, category, field))
    return result


def _without_rules(markdown: str, blocked: set[str]) -> str:
    for heading in ("User Profile", "User preferences", "General Tips"):
        bounds = _section_bounds(markdown, heading)
        if bounds:
            matches = {_bullet_key(item) for item in section_rule_blocks(markdown, heading)
                       if _bullet_key(item.split("\n", 1)[0]) in blocked}
            markdown = (markdown[:bounds[0]] + remove_bullets(markdown[bounds[0]:bounds[1]], blocked | matches)
                        + markdown[bounds[1]:])
    return markdown


def _split_bullet_text_body(block: str) -> tuple[str, str]:
    first, _, rest = block.partition("\n")
    return first.strip(), rest.strip()


def _tier2_group_overlaps(group: Any, tier2_blocks: list[str], ws_hints: dict[str, list[str]]) -> bool:
    if not tier2_blocks:
        return False
    workspaces = [w for w in [group.workspace, *ws_hints.get(group.title.casefold(), [])] if w]
    group_tokens = _topic_tokens(group.title, *(Path(ws).name for ws in workspaces))
    ws_leaves = {Path(ws).name.casefold() for ws in workspaces if len(Path(ws).name) >= 2}
    ws_lower = [ws.casefold() for ws in workspaces]
    for block in tier2_blocks:
        block_cf = block.casefold()
        if any(ws in block_cf for ws in ws_lower):
            return True
        if any(re.search(r"(?<![a-z0-9])" + re.escape(leaf) + r"(?![a-z0-9])", block_cf) for leaf in ws_leaves):
            return True
        if group_tokens & _topic_tokens(block):
            return True
    return False


def _rule_match_tokens(text: str) -> set[str]:
    tokens = {
        tok for tok in re.findall(r"[a-z0-9_-]{2,}", text.casefold())
        if any("a" <= ch <= "z" for ch in tok) and tok not in _RULE_STOP_WORDS
    }
    for sub in list(tokens):
        for part in re.split(r"[-_]+", sub):
            if len(part) >= 2 and any("a" <= ch <= "z" for ch in part) and part not in _RULE_STOP_WORDS:
                tokens.add(part)
    tokens |= _topic_tokens(text)
    return tokens


def _static_rule_score(static_items: list[str], rule: str) -> int:
    r_key = _bullet_key(rule)
    r_tokens = _rule_match_tokens(rule)
    best = 0
    for item in static_items:
        i_key = _bullet_key(item)
        if not i_key:
            continue
        if r_key and (r_key == i_key or r_key in i_key or i_key in r_key):
            return 100
        overlap = len(r_tokens & _rule_match_tokens(item))
        if overlap > best:
            best = overlap
    return best


def _host_static_coverage(rule: str, by_view: dict[str, list[str]] | None) -> set[str]:
    """Return which client views ('agy', 'codex') are covered for `rule` by static host instructions."""
    if by_view is None:
        return {"agy", "codex"}
    shared_items = list(by_view.get("shared") or [])
    agy_items = list(by_view.get("agy") or [])
    codex_items = list(by_view.get("codex") or [])
    s_score = _static_rule_score(shared_items, rule)
    a_score = _static_rule_score(agy_items, rule)
    c_score = _static_rule_score(codex_items, rule)
    if s_score >= 100 or (s_score > 0 and s_score >= max(a_score, c_score)):
        return {"agy", "codex"}
    if a_score >= 100 and c_score >= 100:
        return {"agy", "codex"}
    if a_score > 0 and c_score == 0 and s_score == 0:
        return {"agy"}
    if c_score > 0 and a_score == 0 and s_score == 0:
        return {"codex"}
    if a_score >= 2 and a_score > c_score and s_score == 0:
        return {"agy"}
    if c_score >= 2 and c_score > a_score and s_score == 0:
        return {"codex"}
    if not shared_items and bool(agy_items) != bool(codex_items):
        return {"agy"} if agy_items else {"codex"}
    return {"agy", "codex"}


def build_l0_hygiene_context(
    l0_blocks: list[str],
    current_l1_handbook: str,
    current_l0_summary: str,
    statuses: dict[str, Any],
    affected_titles: set[str],
    *,
    allow_shrink: bool,
    has_compact_target: bool,
) -> tuple[list[dict[str, str]], set[str]]:
    """Build capped L1 read-only context for L0 demotion hygiene and return `(hygiene_context, editable_titles)`."""
    hygiene_context: list[dict[str, str]] = []
    overloaded_titles: set[str] = set()
    if bool(l0_blocks) and not allow_shrink and not has_compact_target:
        ws_hints_ctx, _ = _merged_group_hints(current_l1_handbook, current_l0_summary, statuses)
        active_l1 = [group for group in parse_l1_groups(current_l1_handbook, statuses) if group.is_active]
        overloaded_titles = {group.title.casefold() for group in active_l1 if len(clean_group_narrative(group)) > 4000}
        total_l1_body_chars = sum(len(group.narrative_body) for group in active_l1)
        tier2_blocks = [
            block for block in l0_blocks
            if classify_l0_rule_priority(*_split_bullet_text_body(block)) == 2
        ]
        include_all_small = total_l1_body_chars < 4000
        for group in active_l1:
            if group.title.casefold() in affected_titles:
                continue
            if not include_all_small and not _tier2_group_overlaps(group, tier2_blocks, ws_hints_ctx):
                continue
            candidate_item = {"title": group.title, "narrative_body": group.narrative_body}
            if len(json.dumps(hygiene_context + [candidate_item], ensure_ascii=False)) > 20000:
                continue
            hygiene_context.append(candidate_item)
    editable_titles = affected_titles | {
        item["title"].casefold()
        for item in hygiene_context
        if item["title"].casefold() not in overloaded_titles
    }
    return hygiene_context, editable_titles


def compact_group_superseded_refs(
    dirty_records: list[MemoryRecord],
    all_l2_superseded: list[MemoryRecord],
) -> tuple[set[str], dict[str, L2RefItem]]:
    """Compute retired tokens and repoint map for `--compact-group` L2 link reconciliation."""
    retired_tokens: set[str] = set()
    repoint_tokens: dict[str, L2RefItem] = {}
    sup_pairs = _verified_supersede_pairs(dirty_records, all_l2_superseded)
    next_by_old: dict[str, MemoryRecord] = {old_r.id: new_r for old_r, new_r in sup_pairs}
    for sup_r in all_l2_superseded:
        for tok in (sup_r.id, sup_r.source_file or "", sup_r.slug):
            if tok:
                retired_tokens.add(tok)
                if sup_r.id in next_by_old:
                    repoint_tokens[tok] = render_record_ref_item(next_by_old[sup_r.id])
    return retired_tokens, repoint_tokens


def apply_l0_hygiene_governance(
    raw: dict[str, Any],
    l0: str,
    l1: str,
    current_l0_summary: str,
    previous_views: dict[str, str],
    statuses: dict[str, Any],
    by_view: dict[str, list[str]] | None,
) -> tuple[
    str,
    dict[str, tuple[str, str]],
    set[str],
    dict[str, set[str]],
    set[str],
    list[tuple[str, str]],
    dict[str, dict[str, list[str]]],
]:
    """Validate and apply Stage-2 L0 demotions, near-duplicate merges, and host-static deduplication."""
    host_dup_rules = _list_of_strings(raw.get("host_duplicate_l0_rules", []), "host_duplicate_l0_rules")
    raw_demoted = raw.get("demoted_l0_rules", [])
    if not isinstance(raw_demoted, list) or any(
            not isinstance(item, dict) or any(not isinstance(item.get(field), str)
                                             for field in ("rule", "target_group", "l1_bullet"))
            for item in raw_demoted):
        raise ProviderError("Invalid structured field: demoted_l0_rules")
    raw_merged_dups = raw.get("merged_l0_duplicates", [])
    if not isinstance(raw_merged_dups, list) or any(
            not isinstance(item, dict) or any(not isinstance(item.get(field), str)
                                             for field in ("removed_rule", "kept_rule"))
            for item in raw_merged_dups):
        raise ProviderError("Invalid structured field: merged_l0_duplicates")

    existing_summaries = [current_l0_summary, previous_views.get("agy", ""), previous_views.get("codex", "")]
    active_groups = [group for group in parse_l1_groups(l1, statuses) if group.is_active]
    accepted_demotions = []
    additions: dict[str, list[str]] = {}
    for item in raw_demoted:
        matches = [group for group in active_groups
                   if group.title.casefold() == item["target_group"].strip().casefold()]
        if len(matches) != 1 or not any(resolve_revoked_bullets(summary, explicit=[item["rule"]])
                                        for summary in existing_summaries):
            continue
        accepted_demotions.append(item)
        if item["l1_bullet"].strip():
            additions.setdefault(matches[0].title, []).append(item["l1_bullet"].strip())
    l1 = append_rules_to_group_narratives(l1, additions)
    demoted_keys: set[str] = set()
    for summary in existing_summaries:
        demoted_keys |= resolve_revoked_bullets(
            summary, explicit=[item["rule"] for item in accepted_demotions])
    shared_blocks: dict[str, tuple[str, str]] = {}
    for heading in ("User preferences", "General Tips"):
        for blk in section_rule_blocks(current_l0_summary, heading):
            shared_blocks.setdefault(_bullet_key(blk), (heading, blk))
    shared_hygiene_keys: set[str] = set(demoted_keys)
    view_hygiene_keys: dict[str, set[str]] = {"agy": set(demoted_keys), "codex": set(demoted_keys)}

    proposed_all_texts = [
        l0,
        str(raw.get("updated_l0_agy") or ""),
        str(raw.get("updated_l0_codex") or ""),
        "\n".join("- " + t for t in _list_of_strings(raw.get("tips_list", []), "tips_list")),
        "\n".join("- " + p for p in _list_of_strings(raw.get("preferences_list", []), "preferences_list")),
    ]
    proposed_loose_pool = {
        loose_bullet_key(blk)
        for doc in [*proposed_all_texts, *existing_summaries]
        for heading in ("User Profile", "User preferences", "General Tips")
        for blk in section_rule_blocks(doc, heading)
        if loose_bullet_key(blk)
    } | {
        loose_bullet_key(item)
        for item in (
            _list_of_strings(raw.get("tips_list", []), "tips_list")
            + _list_of_strings(raw.get("preferences_list", []), "preferences_list")
        )
        if loose_bullet_key(item)
    }
    accepted_merged_pairs: list[tuple[str, str]] = []
    for item in raw_merged_dups:
        rem_rule = item["removed_rule"].strip()
        kept_rule = item["kept_rule"].strip()
        if not rem_rule or not kept_rule:
            continue
        rem_exact = _bullet_key(rem_rule)
        kept_exact = _bullet_key(kept_rule)
        if rem_exact == kept_exact:
            continue
        if _rule_overlap_ratio(rem_rule, kept_rule) < 0.7:
            continue
        if loose_bullet_key(kept_rule) not in proposed_loose_pool:
            continue
        rem_shared = {k for k in resolve_revoked_bullets(current_l0_summary, explicit=[rem_rule]) if k != kept_exact}
        kept_loose = loose_bullet_key(kept_rule)
        kept_in_shared = (
            kept_exact in {_bullet_key(b) for h in ("User preferences", "General Tips") for b in section_rule_blocks(l0, h)}
            or (kept_loose and kept_loose in {loose_bullet_key(b) for h in ("User preferences", "General Tips") for b in section_rule_blocks(l0, h)})
            or kept_exact in {_bullet_key(x) for x in _list_of_strings(raw.get("tips_list", []), "tips_list") + _list_of_strings(raw.get("preferences_list", []), "preferences_list")}
            or kept_exact in shared_blocks
        )
        if rem_shared and kept_in_shared:
            shared_hygiene_keys |= rem_shared
            view_hygiene_keys["agy"] |= rem_shared
            view_hygiene_keys["codex"] |= rem_shared
            accepted_merged_pairs.append((rem_rule, kept_rule))
        for vname in ("agy", "codex"):
            v_prev = previous_views.get(vname, "")
            v_prop = str(raw.get("updated_l0_" + vname) or l0)
            rem_v = {k for k in resolve_revoked_bullets(v_prev, explicit=[rem_rule]) if k != kept_exact}
            kept_in_v = (
                kept_exact in {_bullet_key(b) for h in ("User preferences", "General Tips") for b in section_rule_blocks(v_prop, h)}
                or (kept_loose and kept_loose in {loose_bullet_key(b) for h in ("User preferences", "General Tips") for b in section_rule_blocks(v_prop, h)})
                or kept_exact in {_bullet_key(b) for h in ("User preferences", "General Tips") for b in section_rule_blocks(v_prev, h)}
                or (kept_loose and kept_loose in {loose_bullet_key(b) for h in ("User preferences", "General Tips") for b in section_rule_blocks(v_prev, h)})
            )
            if rem_v and kept_in_v:
                view_hygiene_keys[vname] |= rem_v
                if (rem_rule, kept_rule) not in accepted_merged_pairs:
                    accepted_merged_pairs.append((rem_rule, kept_rule))

    moved_to_overlay: dict[str, dict[str, list[str]]] = {
        "agy": {"User preferences": [], "General Tips": []},
        "codex": {"User preferences": [], "General Tips": []},
    }
    for dup in host_dup_rules:
        covered = _host_static_coverage(dup, by_view)
        uncovered = {"agy", "codex"} - covered
        dup_shared = resolve_revoked_bullets(current_l0_summary, explicit=[dup])
        if dup_shared:
            shared_hygiene_keys |= dup_shared
            for cv in covered:
                view_hygiene_keys[cv] |= dup_shared
            for uv in uncovered:
                for key in dup_shared:
                    entry = shared_blocks.get(key)
                    if entry is not None:
                        moved_to_overlay[uv][entry[0]].append(entry[1])
        for view in ("agy", "codex"):
            dup_view = resolve_revoked_bullets(previous_views.get(view, ""), explicit=[dup]) - dup_shared
            if dup_view and view in covered:
                view_hygiene_keys[view] |= dup_view
    all_hygiene_keys = shared_hygiene_keys | view_hygiene_keys["agy"] | view_hygiene_keys["codex"]
    return (
        l1,
        shared_blocks,
        shared_hygiene_keys,
        view_hygiene_keys,
        all_hygiene_keys,
        accepted_merged_pairs,
        moved_to_overlay,
    )


def reconcile_shared_l0(
    *,
    raw: dict[str, Any],
    l0: str,
    current_l0_summary: str,
    effective_dirty_for_rules: list[MemoryRecord],
    superseded_records: list[MemoryRecord] | None,
    revoked_rules: list[str] | None,
    shared_blocks: dict[str, tuple[str, str]],
    shared_hygiene_keys: set[str],
    all_hygiene_keys: set[str],
    accepted_merged_pairs: list[tuple[str, str]],
    allow_shrink: bool,
) -> tuple[str, set[str], set[str]]:
    """Enforce protection, rescoping, and near-duplicate post-verification on the shared L0 summary."""
    revoked = resolve_revoked_bullets(current_l0_summary, superseded_records, revoked_rules)
    rescoping = _excluded_rules([r for r in effective_dirty_for_rules if r.applicability in ("agy_only", "codex_only")], ())
    rescoping |= resolve_revoked_bullets(current_l0_summary, explicit=list(rescoping))
    rescoping |= all_hygiene_keys
    revoked |= rescoping
    universal_tips = [item for item in _record_rules(effective_dirty_for_rules, "tip", "extracted_tips")
                      if _bullet_key(item) not in shared_hygiene_keys]
    universal_preferences = [item for item in _record_rules(effective_dirty_for_rules, "preference", "extracted_preferences")
                             if _bullet_key(item) not in shared_hygiene_keys]
    protected = {_bullet_key(item) for heading in ("User Profile", "User preferences", "General Tips")
                 for item in section_rule_blocks(current_l0_summary, heading)}
    allowed = {_bullet_key(item) for item in universal_tips + universal_preferences} | protected
    blocked = (_excluded_rules(effective_dirty_for_rules, ("universal",)) - allowed) | rescoping
    l0 = _without_rules(l0, blocked)
    tips = [item for item in _list_of_strings(raw.get("tips_list"), "tips_list")
            if _bullet_key(item) not in blocked] + universal_tips
    preferences = [item for item in _list_of_strings(raw.get("preferences_list"), "preferences_list")
                   if _bullet_key(item) not in blocked] + universal_preferences
    l0 = _merge_protected_section(current_l0_summary, l0, "User Profile", [], revoked_keys=revoked, allow_shrink=allow_shrink)
    l0 = _merge_protected_section(current_l0_summary, l0, "User preferences", preferences, revoked_keys=revoked, allow_shrink=allow_shrink)
    l0 = _merge_protected_section(current_l0_summary, l0, "General Tips", tips, revoked_keys=revoked, allow_shrink=allow_shrink)

    # Post-verify any `merged_l0_duplicates` kept_rule is actually retained in `l0`; if not, restore removed_rule.
    if accepted_merged_pairs:
        final_l0_loose = {
            loose_bullet_key(b)
            for h in ("User Profile", "User preferences", "General Tips")
            for b in section_rule_blocks(l0, h)
        }
        for rem_r, kept_r in accepted_merged_pairs:
            if loose_bullet_key(kept_r) not in final_l0_loose:
                rem_k = _bullet_key(rem_r)
                entry = shared_blocks.get(rem_k)
                if entry is not None:
                    l0 = _merge_protected_section("", l0, entry[0], [entry[1]], allow_shrink=False)
                    rescoping.discard(rem_k)

    # Authorize exact old bullet keys that were collapsed into a cleaner equivalent loose_bullet_key in `l0`.
    for heading in ("User preferences", "General Tips"):
        new_exact_keys = {_bullet_key(b) for b in section_rule_blocks(l0, heading)}
        new_loose_keys = {loose_bullet_key(b) for b in section_rule_blocks(l0, heading) if loose_bullet_key(b)}
        for old_blk in section_rule_blocks(current_l0_summary, heading):
            ok = _bullet_key(old_blk)
            olk = loose_bullet_key(old_blk)
            if ok not in new_exact_keys and olk and olk in new_loose_keys:
                rescoping.add(ok)

    return l0, revoked, rescoping


def reconcile_client_l0_views(
    *,
    raw: dict[str, Any],
    l0: str,
    previous_views: dict[str, str],
    effective_dirty_for_rules: list[MemoryRecord],
    superseded_records: list[MemoryRecord] | None,
    revoked_rules: list[str] | None,
    revoked: set[str],
    rescoping: set[str],
    view_hygiene_keys: dict[str, set[str]],
    moved_to_overlay: dict[str, dict[str, list[str]]],
    allow_shrink: bool,
) -> dict[str, str]:
    """Build isolated `agy` and `codex` L0 views with shared rules, overlays, and opposite-client exclusion."""
    views: dict[str, str] = {}
    for view, applicability, other in (("agy", "agy_only", "codex"), ("codex", "codex_only", "agy")):
        proposed = raw.get("updated_l0_" + view, l0)
        if not isinstance(proposed, str):
            raise ProviderError("Invalid consolidation view: " + view)
        proposed = proposed if proposed.strip() else l0
        previous = previous_views.get(view, "")
        opposite = previous_views.get(other, "")
        view_hyg = view_hygiene_keys[view]
        moved_prefs = moved_to_overlay[view]["User preferences"]
        moved_tips = moved_to_overlay[view]["General Tips"]
        moved_keys = {_bullet_key(item) for item in moved_prefs + moved_tips}
        shared_keys = {_bullet_key(item) for heading in ("User Profile", "User preferences", "General Tips")
                       for item in section_rule_blocks(l0, heading)}
        own_keys = {_bullet_key(item) for heading in ("User Profile", "User preferences", "General Tips")
                    for item in section_rule_blocks(previous, heading)}
        opposite_keys = {_bullet_key(item) for heading in ("User Profile", "User preferences", "General Tips")
                         for item in section_rule_blocks(opposite, heading)}
        own_tips = [item for item in _record_rules(effective_dirty_for_rules, "tip", "extracted_tips", applicability)
                    if _bullet_key(item) not in view_hyg]
        own_preferences = [item for item in _record_rules(effective_dirty_for_rules, "preference", "extracted_preferences", applicability)
                           if _bullet_key(item) not in view_hyg]
        own_allowed = {_bullet_key(item) for item in own_tips + own_preferences} | shared_keys | own_keys | moved_keys
        opposite_rescoping = _excluded_rules([r for r in effective_dirty_for_rules if r.applicability == ("codex_only" if view == "agy" else "agy_only")], ())
        opposite_rescoping |= resolve_revoked_bullets(previous, explicit=list(opposite_rescoping))
        excluded = ((_excluded_rules(effective_dirty_for_rules, ("universal", applicability)) | opposite_keys) - own_allowed) | opposite_rescoping
        view_superseded = [record for record in (superseded_records or [])
                           if record.applicability in ("universal", applicability)]
        explicit_view_revoked = resolve_revoked_bullets(previous, view_superseded, revoked_rules)
        view_revoked = ((revoked - rescoping) | view_hyg | opposite_rescoping | explicit_view_revoked) - (moved_keys - explicit_view_revoked)
        proposed = _without_rules(proposed, excluded | view_revoked)
        for heading, extra in (("User Profile", []),
                               ("User preferences", own_preferences + moved_prefs),
                               ("General Tips", own_tips + moved_tips)):
            old_rules = [item for item in section_rule_blocks(previous, heading)
                         if _bullet_key(item) not in excluded and _bullet_key(item) not in view_revoked]
            proposed = _merge_protected_section(l0, proposed, heading, ([] if allow_shrink else old_rules) + extra, revoked_keys=view_revoked, allow_shrink=allow_shrink)
        views[view] = proposed
    return views

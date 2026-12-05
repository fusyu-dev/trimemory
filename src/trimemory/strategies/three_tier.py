from __future__ import annotations

import json
import re
from typing import Any

from trimemory.adapters import render_turns_with_budget, sanitize_secrets
from trimemory.config import normalize_language
from trimemory.hierarchy import (
    _ref_topic_stem,
    _topic_tokens,
    extract_l2_ref_tokens as _extract_l2_ref_tokens,
    format_l2_ref_lines as _format_l2_ref_lines,
    merge_and_validate_compact_group,
    merge_l1_sections,
    parse_l1_groups,
    repoint_l0_group_references,
    validate_l1_narratives,
)
from trimemory.models import (
    CanonicalSession,
    ConsolidationPatch,
    MemoryRecord,
    ProviderError,
    Stage1ExtractionResult,
    StrategyLLMRequest,
    VALID_APPLICABILITIES,
    VALID_CATEGORIES,
)
from trimemory.providers import LLMProvider
from trimemory.rules import (
    bullet_key as _bullet_key,
    has_near_duplicate_l0_rules as _has_near_duplicate_l0_rules,
    revoked_bullet_keys as _revoked_bullet_keys,
    rule_overlap_ratio as _rule_overlap_ratio,
    rule_overlap_tokens as _rule_overlap_tokens,
    section_bounds as _section_bounds,
    section_bullets,
    section_rule_blocks,
    split_rule_blocks,
)

from .base import MemoryStrategy, register_strategy
from .guards import (
    _RULE_STOP_WORDS,
    _attach_unlinked_dirty_records,
    _candidate_record_rules,
    _eligible_rule_record,
    _excluded_rules,
    _host_static_coverage,
    _l1_section_context,
    _list_of_strings,
    _merge_protected_section,
    _merged_group_hints,
    _preserve_group_l2_refs,
    _preserve_group_metadata_tags,
    _preserve_missing_groups,
    _record_rules,
    _rule_match_tokens,
    _split_bullet_text_body,
    _static_rule_score,
    _tier2_group_overlaps,
    _verified_supersede_pairs,
    _without_rules,
    apply_l0_hygiene_governance,
    build_l0_hygiene_context,
    compact_group_superseded_refs,
    reconcile_client_l0_views,
    reconcile_shared_l0,
)
from .prompts import (
    ACTIVE_STAGE1_SCHEMA,
    CONSOLIDATION_DEDUP_SCHEMA,
    CONSOLIDATION_SCHEMA,
    RUNBOOK_PROMOTION_SCHEMA,
    STAGE1_SCHEMA,
    _ACTIVE_REMEMBER_CONTRACT,
    _ACTIVE_REMEMBER_CONTRACT_EN,
    _ACTIVE_REMEMBER_CONTRACT_ZH,
    _CONSOLIDATION_CONTRACT,
    _CONSOLIDATION_CONTRACT_EN,
    _CONSOLIDATION_CONTRACT_ZH,
    _L1_ALLOW_SHRINK_CLAUSE,
    _L1_ALLOW_SHRINK_CLAUSE_EN,
    _L1_ALLOW_SHRINK_CLAUSE_ZH,
    _L1_COMPACT_GROUP_CLAUSE_TPL,
    _L1_COMPACT_GROUP_CLAUSE_TPL_EN,
    _L1_COMPACT_GROUP_CLAUSE_TPL_ZH,
    _L1_INCREMENTAL_CLAUSE,
    _L1_INCREMENTAL_CLAUSE_EN,
    _L1_INCREMENTAL_CLAUSE_ZH,
    _LIST,
    _STAGE1_EXTRACTION_CONTRACT,
    _STAGE1_EXTRACTION_CONTRACT_EN,
    _STAGE1_EXTRACTION_CONTRACT_ZH,
    _STR,
    _schema,
    build_active_remember_prompts,
    build_compact_group_l1_input,
    build_consolidation_l1_clause,
    build_consolidation_prompts,
    build_host_rules_prompt,
    build_runbook_promotion_prompts,
    build_stage1_prompts,
)

__all__ = [
    "ACTIVE_STAGE1_SCHEMA",
    "CONSOLIDATION_DEDUP_SCHEMA",
    "CONSOLIDATION_SCHEMA",
    "RUNBOOK_PROMOTION_SCHEMA",
    "STAGE1_SCHEMA",
    "ThreeTierStrategy",
]


@register_strategy
class ThreeTierStrategy(MemoryStrategy):
    name = "three_tier"

    def set_language(self, language: str | None) -> None:
        self._language = normalize_language(language)

    def _effective_language(self) -> str:
        return normalize_language(getattr(self, "_language", "auto"))

    def set_host_static_rules(
        self,
        static_bullets: list[str] | None,
        existing_l0_rules: list[str] | None = None,
        *,
        by_view: dict[str, list[str]] | None = None,
    ) -> None:
        combined = list(static_bullets or [])
        if by_view is not None:
            self._host_static_rules_by_view: dict[str, list[str]] | None = {
                view: list(items) for view, items in by_view.items()
            }
            for items in self._host_static_rules_by_view.values():
                for item in items:
                    if item not in combined:
                        combined.append(item)
        else:
            self._host_static_rules_by_view = None
        self._host_static_rules = combined
        self._existing_l0_rules = list(existing_l0_rules or [])

    def _host_rules_prompt(self, *, stage: str = "stage1", include_existing: bool = False) -> str:
        return build_host_rules_prompt(
            getattr(self, "_host_static_rules", []),
            getattr(self, "_host_static_rules_by_view", None),
            getattr(self, "_existing_l0_rules", []),
            lang=self._effective_language(),
            stage=stage,
            include_existing=include_existing,
        )

    def set_l0_views(self, views: dict[str, str]) -> None:
        # Optional context hook: older third-party strategies need not implement it.
        self._l0_views = dict(views)

    def set_stage1_candidates(self, candidates: list[dict[str, str]] | None) -> None:
        # Optional context hook for passive scan supersession without changing positional signature.
        self._stage1_candidates = list(candidates) if candidates else []

    def set_passive_superseded(self, records: list[MemoryRecord] | None) -> None:
        # Optional context hook: passive L2 replacements repoint L1 refs without revoking L0 rules.
        self._passive_superseded = list(records) if records else []

    def set_prior_window_summaries(self, summaries: list[str] | None) -> None:
        # Optional context hook: bridge earlier window conclusions into subsequent windows.
        self._prior_window_summaries = [item.strip() for item in (summaries or []) if isinstance(item, str) and item.strip()]

    def build_stage1_request(self, session: CanonicalSession, *, active_candidates: list[dict[str, str]] | None = None) -> StrategyLLMRequest:
        candidates = active_candidates if active_candidates is not None else getattr(self, "_stage1_candidates", None)
        prior_summaries = [
            item.strip()[:240]
            for item in (getattr(self, "_prior_window_summaries", None) or [])
            if isinstance(item, str) and item.strip()
        ][-3:]
        system, user = build_stage1_prompts(
            session,
            lang=self._effective_language(),
            host_block=self._host_rules_prompt(stage="stage1", include_existing=True),
            candidates=candidates,
            prior_summaries=prior_summaries,
        )
        return StrategyLLMRequest(system, user, STAGE1_SCHEMA, "stage1_extraction")

    def build_active_remember_request(
        self,
        instruction: str,
        *,
        workspace: str = "",
        source_agent: str = "manual",
        existing_l0_summary: str = "",
        active_candidates: list[dict[str, str]] | None = None,
    ) -> StrategyLLMRequest:
        system, user = build_active_remember_prompts(
            instruction,
            lang=self._effective_language(),
            host_block=self._host_rules_prompt(stage="remember", include_existing=True),
            workspace=workspace,
            source_agent=source_agent,
            existing_l0_summary=existing_l0_summary,
            active_candidates=active_candidates,
        )
        return StrategyLLMRequest(system, user, ACTIVE_STAGE1_SCHEMA, "active_remember")

    def build_runbook_promotion_request(
        self,
        records: list[MemoryRecord],
        *,
        slug_hint: str = "",
        title_hint: str = "",
    ) -> StrategyLLMRequest:
        system, user = build_runbook_promotion_prompts(
            records,
            lang=self._effective_language(),
            slug_hint=slug_hint,
            title_hint=title_hint,
        )
        return StrategyLLMRequest(system, user, RUNBOOK_PROMOTION_SCHEMA, "runbook_promotion")

    def parse_runbook_promotion(
        self,
        raw_json: dict[str, Any],
        *,
        default_workspace: str = "",
        default_applicability: str = "universal",
        slug_override: str = "",
        title_override: str = "",
    ) -> dict[str, Any]:
        if not isinstance(raw_json, dict):
            raise ProviderError("Invalid runbook promotion output")
        title = (title_override or str(raw_json.get("title") or "")).strip()
        raw_slug = (slug_override or str(raw_json.get("slug") or "")).strip()
        slug = re.sub(r"[^a-z0-9-]+", "-", raw_slug.lower()).strip("-_")
        if not slug:
            slug = re.sub(r"[^\w-]+", "-", title.lower(), flags=re.UNICODE).strip("-_")[:64]
        summary = str(raw_json.get("summary") or "").strip()
        body = str(raw_json.get("runbook_markdown") or "").strip()
        tags = _list_of_strings(raw_json.get("tags", []), "tags")
        workspace = str(raw_json.get("workspace") or "").strip() or default_workspace
        applicability = str(raw_json.get("applicability") or "").strip()
        if applicability not in ("universal", "agy_only", "codex_only"):
            applicability = default_applicability if default_applicability in ("universal", "agy_only", "codex_only") else "universal"
        if not title or not slug or not body:
            raise ProviderError("Runbook promotion requires non-empty title, slug, and runbook_markdown")
        return {
            "title": title,
            "slug": slug,
            "summary": summary or title,
            "runbook_markdown": sanitize_secrets(body),
            "tags": tags,
            "workspace": workspace,
            "applicability": applicability,
        }

    def parse_stage1_result(self, raw_json: dict[str, Any], *, default_workspace: str = "") -> Stage1ExtractionResult:
        if not isinstance(raw_json, dict) or not isinstance(raw_json.get("should_retain"), bool):
            raise ProviderError("Invalid should_retain in Stage-1 output")
        category = raw_json.get("category", "rollout")
        if category not in VALID_CATEGORIES:
            raise ProviderError("Invalid memory category in Stage-1 output")
        fields = {}
        for field in ("title", "slug", "workspace", "rollout_summary"):
            value = raw_json.get(field, "")
            if not isinstance(value, str):
                raise ProviderError("Invalid structured field: " + field)
            fields[field] = value.strip()
        for field in ("tags", "extracted_tips", "extracted_preferences", "superseded_slugs", "revoked_rules"):
            fields[field] = _list_of_strings(raw_json.get(field, []), field)
        fields["slug"] = re.sub(r"[^\w-]+", "-", fields["slug"].lower(), flags=re.UNICODE).strip("-_")
        scope = raw_json.get("scope")
        if scope is None:
            scope = "project" if category in ("rollout", "troubleshooting") and (fields["workspace"] or default_workspace) else "global"
        if scope not in ("project", "global"):
            raise ProviderError("Invalid memory scope in Stage-1 output")
        fields["scope"] = scope
        if scope == "project":
            fields["workspace"] = fields["workspace"] or default_workspace
            fields["extracted_tips"] = []
            fields["extracted_preferences"] = []
        applicability = raw_json.get("applicability", "universal")
        fields["applicability"] = applicability if applicability in ("universal", "agy_only", "codex_only") else "universal"
        if raw_json["should_retain"] and not all(fields[key] for key in ("title", "slug", "rollout_summary")):
            raise ProviderError("Retained Stage-1 output needs title, slug and rollout_summary")
        return Stage1ExtractionResult(should_retain=raw_json["should_retain"], category=category, **fields)

    def run_consolidation(
        self,
        *,
        provider: LLMProvider,
        dirty_records: list[MemoryRecord],
        current_l0_summary: str,
        current_l1_handbook: str,
        mode: str = "batch_daily",
        superseded_records: list[MemoryRecord] | None = None,
        passive_superseded_records: list[MemoryRecord] | None = None,
        revoked_rules: list[str] | None = None,
        allow_shrink: bool = False,
        compact_group: str | None = None,
    ) -> ConsolidationPatch:
        if mode not in ("batch_daily", "incremental_single"):
            raise ValueError("Unknown consolidation mode: " + mode)
        if compact_group and allow_shrink:
            raise ValueError("compact_group cannot be combined with allow_shrink")
        passive_sup = (
            list(passive_superseded_records)
            if passive_superseded_records is not None
            else list(getattr(self, "_passive_superseded", None) or [])
        )
        self._passive_superseded = []
        all_l2_superseded = list({r.id: r for r in [*(superseded_records or []), *passive_sup]}.values())
        l2_sup_ids = {r.id for r in all_l2_superseded}
        effective_dirty_for_rules = [r for r in dirty_records if r.id not in l2_sup_ids]
        records = [record.to_dict() for record in effective_dirty_for_rules]
        superseded_payload = [record.to_dict() for record in all_l2_superseded]
        previous_views = getattr(self, "_l0_views", {})
        from ..storage.engine import _parse_markdown
        metadata, _ = _parse_markdown(current_l1_handbook)
        statuses = metadata.get("trimemory_task_groups") if "trimemory_task_groups" in metadata else metadata.get("agent_memory_task_groups", {})
        if not isinstance(statuses, dict):
            statuses = {}

        lang = self._effective_language()
        compact_target = None
        if compact_group and compact_group.strip():
            want_key = compact_group.strip().casefold()
            active_for_compact = [g for g in parse_l1_groups(current_l1_handbook, statuses) if g.is_active]
            compact_target = next((g for g in active_for_compact if g.title.casefold() == want_key), None)
            if compact_target is None:
                raise ValueError("Active Task Group not found: " + compact_group.strip())
            ws_hints_c, app_hints_c = _merged_group_hints(current_l1_handbook, current_l0_summary, statuses)
            directory_c = [
                {
                    "title": g.title,
                    "workspace": g.workspace or (ws_hints_c.get(g.title.casefold()) or [""])[0],
                    "applicability": g.applicability or app_hints_c.get(g.title.casefold(), "universal"),
                }
                for g in active_for_compact
            ]
            effective_l1_input = build_compact_group_l1_input(
                directory_c,
                current_l1_handbook[compact_target.start:compact_target.end],
                lang=lang,
            )
            affected_titles = {compact_target.title.casefold()}
            revoked_groups = [compact_target.title]
            l1_clause = build_consolidation_l1_clause(
                lang=lang, allow_shrink=allow_shrink, compact_target_title=compact_target.title
            )
        else:
            l1_context, affected_titles, revoked_groups = _l1_section_context(
                current_l1_handbook, current_l0_summary, dirty_records, all_l2_superseded
            )
            effective_l1_input = current_l1_handbook if allow_shrink else l1_context
            l1_clause = build_consolidation_l1_clause(lang=lang, allow_shrink=allow_shrink)

        l0_blocks = [
            block
            for summary in (current_l0_summary, *previous_views.values())
            for heading in ("General Tips", "User preferences")
            for block in section_rule_blocks(summary, heading)
        ]
        use_dedup_schema = _has_near_duplicate_l0_rules(l0_blocks)
        hygiene_context, editable_titles = build_l0_hygiene_context(
            l0_blocks,
            current_l1_handbook,
            current_l0_summary,
            statuses,
            affected_titles,
            allow_shrink=allow_shrink,
            has_compact_target=compact_target is not None,
        )
        system, user = build_consolidation_prompts(
            lang=lang,
            mode=mode,
            current_l0_summary=current_l0_summary,
            previous_views=previous_views,
            effective_l1_input=effective_l1_input,
            l1_clause=l1_clause,
            hygiene_context=hygiene_context,
            superseded_payload=superseded_payload,
            revoked_rules=revoked_rules,
            records=records,
            host_block=self._host_rules_prompt(stage="stage2", include_existing=False),
            use_dedup_schema=use_dedup_schema,
        )
        req_schema = CONSOLIDATION_DEDUP_SCHEMA if use_dedup_schema else CONSOLIDATION_SCHEMA
        raw = provider.generate_structured(
            system_prompt=system,
            user_prompt=sanitize_secrets(user),
            json_schema=req_schema,
            schema_name="memory_consolidation",
        )
        if not isinstance(raw, dict):
            raise ProviderError("Invalid consolidation output")
        l0 = raw.get("updated_l0_summary")
        l1 = raw.get("updated_l1_handbook")
        if not isinstance(l0, str) or not isinstance(l1, str) or (not allow_shrink and current_l0_summary.strip() and not l0.strip()):
            raise ProviderError("Consolidation returned empty or invalid documents")

        compact_new_titles: list[str] = []
        compact_is_split_renamed = False
        if compact_target is not None:
            retired_tokens, repoint_tokens = compact_group_superseded_refs(dirty_records, all_l2_superseded)
            l1, compact_new_titles, compact_is_split_renamed = merge_and_validate_compact_group(
                current_l1_handbook,
                l1,
                compact_target.title,
                group_statuses=statuses,
                retired_ref_tokens=retired_tokens,
                repoint_map=repoint_tokens,
            )
            validate_l1_narratives(
                current_l1_handbook,
                l1,
                group_statuses=statuses,
                revoked_groups=revoked_groups,
                require_all_active=not compact_is_split_renamed,
            )
        elif not allow_shrink:
            l1 = merge_l1_sections(current_l1_handbook, l1, affected_titles, editable_titles=editable_titles)
            validate_l1_narratives(
                current_l1_handbook,
                l1,
                group_statuses=statuses,
                revoked_groups=revoked_groups,
                require_all_active=True,
            )

        (
            l1,
            shared_blocks,
            shared_hygiene_keys,
            view_hygiene_keys,
            all_hygiene_keys,
            accepted_merged_pairs,
            moved_to_overlay,
        ) = apply_l0_hygiene_governance(
            raw,
            l0,
            l1,
            current_l0_summary,
            previous_views,
            statuses,
            getattr(self, "_host_static_rules_by_view", None),
        )
        l0, revoked, rescoping = reconcile_shared_l0(
            raw=raw,
            l0=l0,
            current_l0_summary=current_l0_summary,
            effective_dirty_for_rules=effective_dirty_for_rules,
            superseded_records=superseded_records,
            revoked_rules=revoked_rules,
            shared_blocks=shared_blocks,
            shared_hygiene_keys=shared_hygiene_keys,
            all_hygiene_keys=all_hygiene_keys,
            accepted_merged_pairs=accepted_merged_pairs,
            allow_shrink=allow_shrink,
        )
        views = reconcile_client_l0_views(
            raw=raw,
            l0=l0,
            previous_views=previous_views,
            effective_dirty_for_rules=effective_dirty_for_rules,
            superseded_records=superseded_records,
            revoked_rules=revoked_rules,
            revoked=revoked,
            rescoping=rescoping,
            view_hygiene_keys=view_hygiene_keys,
            moved_to_overlay=moved_to_overlay,
            allow_shrink=allow_shrink,
        )

        if compact_target is not None and (compact_is_split_renamed or len(compact_new_titles) > 1):
            l0 = repoint_l0_group_references(l0, compact_target.title, compact_new_titles, compact_target.applicability)
            for vname in ("agy", "codex"):
                views[vname] = repoint_l0_group_references(
                    views[vname], compact_target.title, compact_new_titles, compact_target.applicability
                )

        if not allow_shrink:
            l1 = _preserve_group_metadata_tags(current_l1_handbook, l1)
            l1 = _preserve_group_l2_refs(
                current_l1_handbook,
                l1,
                superseded_records=all_l2_superseded,
                dirty_records=dirty_records,
                l0_summary=l0,
                skip_group_titles={compact_target.title} if compact_target is not None else None,
            )
            l1 = _attach_unlinked_dirty_records(
                l1, l0, dirty_records, excluded_ids=l2_sup_ids, old_handbook=current_l1_handbook
            )
        changelog = raw.get("changelog", "")
        if not isinstance(changelog, str):
            raise ProviderError("Invalid consolidation changelog")
        return ConsolidationPatch(
            updated_l0_summary=l0,
            updated_l1_handbook=l1,
            updated_l0_agy=views["agy"],
            updated_l0_codex=views["codex"],
            tips_list=section_rule_blocks(l0, "General Tips"),
            preferences_list=section_rule_blocks(l0, "User preferences"),
            changelog=changelog,
            processed_ids=[record.id for record in dirty_records],
            rescoping_revoked=sorted(rescoping),
            revoked_l1_groups=revoked_groups,
        )

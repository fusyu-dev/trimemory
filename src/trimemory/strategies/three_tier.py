from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

from trimemory.adapters import render_turns_with_budget, sanitize_secrets
from trimemory.config import normalize_language
from trimemory.hierarchy import (
    L2RefItem,
    append_items_to_group_refs,
    append_rules_to_group_narratives,
    applicability_compatible,
    clean_group_narrative,
    extract_l2_ref_tokens as _extract_l2_ref_tokens,
    format_l2_ref_items,
    format_l2_ref_lines as _format_l2_ref_lines,
    match_task_group_for_auto_attach,
    match_task_group_for_record,
    match_unscoped_task_group,
    merge_and_validate_compact_group,
    merge_l1_sections,
    parse_l0_applicability_hints,
    parse_l0_workspace_group_hints,
    parse_l1_groups,
    parse_l2_ref_items,
    prune_or_repoint_l1_refs,
    render_record_ref_item,
    repoint_l0_group_references,
    validate_l1_narratives,
    workspaces_overlap,
    _topic_tokens,
    _ref_topic_stem,
)
from trimemory.models import CanonicalSession, ConsolidationPatch, MemoryRecord, ProviderError, Stage1ExtractionResult, StrategyLLMRequest, VALID_APPLICABILITIES, VALID_CATEGORIES
from trimemory.providers import LLMProvider
from trimemory.rules import (bullet_key as _bullet_key, classify_l0_rule_priority,
                             dedupe_l0_escaped_variants,
                             has_near_duplicate_l0_rules as _has_near_duplicate_l0_rules,
                             loose_bullet_key,
                             prefer_clean_rule_variant, remove_bullets,
                             revoked_bullet_keys as _revoked_bullet_keys,
                             resolve_revoked_bullets,
                             rule_overlap_ratio as _rule_overlap_ratio,
                             rule_overlap_tokens as _rule_overlap_tokens,
                             section_bounds as _section_bounds,
                             section_bullets, section_rule_blocks)
from .base import MemoryStrategy, register_strategy


def _schema(properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


_STR = {"type": "string"}
_LIST = {"type": "array", "items": {"type": "string"}}
STAGE1_SCHEMA = _schema({
    "should_retain": {"type": "boolean"},
    "category": {"type": "string", "enum": ["preference", "tip", "rollout", "troubleshooting"]},
    "title": _STR,
    "slug": _STR,
    "tags": _LIST,
    "workspace": _STR,
    "applicability": {"type": "string", "enum": ["universal", "agy_only", "codex_only"]},
    "scope": {"type": "string", "enum": ["global", "project"]},
    "rollout_summary": _STR,
    "extracted_tips": _LIST,
    "extracted_preferences": _LIST,
    "superseded_slugs": _LIST,
})
ACTIVE_STAGE1_SCHEMA = _schema({
    **STAGE1_SCHEMA["properties"],
    "revoked_rules": _LIST,
    "category": {"type": "string", "enum": ["preference", "tip", "troubleshooting", "note"]},
})
CONSOLIDATION_SCHEMA = _schema({
    "updated_l0_summary": _STR,
    "updated_l0_agy": _STR,
    "updated_l0_codex": _STR,
    "updated_l1_handbook": _STR,
    "tips_list": _LIST,
    "preferences_list": _LIST,
    "host_duplicate_l0_rules": _LIST,
    "demoted_l0_rules": {"type": "array", "items": _schema({"rule": _STR, "target_group": _STR, "l1_bullet": _STR})},
    "changelog": _STR,
})
CONSOLIDATION_DEDUP_SCHEMA = _schema({
    **CONSOLIDATION_SCHEMA["properties"],
    "merged_l0_duplicates": {"type": "array", "items": _schema({"removed_rule": _STR, "kept_rule": _STR})},
})
RUNBOOK_PROMOTION_SCHEMA = _schema({
    "title": _STR,
    "slug": _STR,
    "summary": _STR,
    "runbook_markdown": _STR,
    "tags": _LIST,
    "workspace": _STR,
    "applicability": {"type": "string", "enum": ["universal", "agy_only", "codex_only"]},
})


_STAGE1_EXTRACTION_CONTRACT_EN = """
Gate 1 (Retention & Evidence Anchor): Retain non-obvious runtime constraints, service topologies, subtle configuration traps, and verified workflows discovered through multi-step debugging or live observation. Reject small talk, pure Q&A without local verification, routine git commits, discarded throwaway demos, routine health checks, and unverified guesses. Every retained rollout_summary must state: (1) verified conclusion, (2) concrete evidence (command output, source location, or log observation), and (3) applicability boundary / caveats. Date-stamp time-sensitive observations (tickets, quotas, routes) and separate confirmed facts from open items.
Gate 2 (Rule Hygiene): Strictly forbid extracting five categories into extracted_tips or extracted_preferences:
1. Trivial compliance ("follow user instructions", "inspect errors before fixing", "delete temp files when asked").
2. One-off conversational nudges ("user asked to be brief once"); never write "When the user says X -> do Y" rules.
3. Duplicates of host static AGENTS.md rules or existing L0 rules (including cross-language English/Chinese semantic equivalents). If the entire session only repeats already-covered rules with no new independent project facts, set should_retain to false.
4. Transient PIDs, temporary build numbers, or unverified hypotheses.
5. Explicit scope=project vs global: project-specific details belong only in rollout_summary (for L1 project handbooks) with extracted_tips=[] and extracted_preferences=[]. Truly cross-project machine-wide invariants use scope=global (workspace may be empty).
Gate 3 (Client Decoupling): Separate enduring user intent/facts from whichever agent client happened to run the session. Only configurations strictly tied to one client's private internals (e.g. ~/.codex/agents/*.toml or ~/.gemini/config/) should be codex_only or agy_only; otherwise set applicability=universal. Never equate source_agent with applicability.
Gate 4 (Cross-Session Correction): Shared rules express stable cross-agent behavior; project details sink to L1/L2. When active same-project candidates are provided, populate superseded_slugs with exact id (preferred) or slug ONLY if this session's verified evidence explicitly refutes, fixes, or obsoletes that candidate; otherwise [].
""".strip()

_STAGE1_EXTRACTION_CONTRACT_ZH = """
第一关：判断 should_retain（正向显著性 + 证据锚点）。重点保留无法从代码字面或单次状态直接读出、经多步排障/实测对比才证实的隐式运行约束、链路拓扑、配置陷阱与闭环工作流；拒绝寒暄、无本地验证发现的纯问答、常规 git commit、已删除的临时演示、常规健康检查及未经验证的猜测。保留的 rollout_summary 须包含三要素：已核实结论/规律 + 验证依据（具体命令输出、源码位置或观测日志） + 适用边界/防坑提示；涉及工单、配额、线路等随时间变化的事项须注明观测日期，明确区分“已证实事实”与“待后续确认项”，严禁把时点快照写成永久定论。
第二关：严格禁止以下五类规则进入 extracted_tips 或 extracted_preferences：
1. 常识性服从，例如“采纳多个方案全部实现”“问占用高先采样进程”“让删临时文件就删”“报错去查原因解决”。
2. 将单轮提醒固化为规则；禁止使用“当用户说……时 -> ……”的表述。
3. 重复宿主 AGENTS.md 静态规则或现有 L0 规则（含中英文跨语种语义等价或近似规则）：凡已被提供的宿主静态规则或现有 L0 覆盖的规则，严禁重复提炼到 extracted_tips 或 extracted_preferences；若整场会话仅涉及已被覆盖的规则且无新的独立项目事实，should_retain 设为 false。
4. 将瞬时 PID、临时版本号或未经验证的假设固化为规则。
5. 明确填写 scope=project 或 global。project 的细节只能写入 rollout_summary，供 L1 项目章节使用；extracted_tips 与 extracted_preferences 必须为 []。真正跨项目的全机不变量设为 global，workspace 可为空。
第三关：语义脱壳。分离持久的用户意图或事实与当次偶然使用的客户端工具和 API。只有纯粹配置某客户端私有内部机制（例如 ~/.codex/agents/*.toml、~/.gemini/config/）才分别设为 codex_only 或 agy_only，其余通用事项一律设为 universal；不要把会话来源等同于适用范围。
第四关：跨 Agent 泛化、项目下沉与跨会话纠错。共享规则只表达跨 Agent 的稳定行为或事实，项目细节归入项目记忆，客户端专属内容仅供对应客户端；若提供了同项目既有活跃记忆候选，仅当本轮通过实测证据明确推翻、修复或使某条旧候选过期失效时，才将其精确 id（优先）或 slug 填入 superseded_slugs，否则保持为 []。
""".strip()

_ACTIVE_REMEMBER_CONTRACT_EN = """
Gate 1 (Explicit Intent & Baseline Deduplication): Retain explicit user requests to remember, update, correct, or revoke preferences, rules, environment facts, or troubleshooting conclusions without requiring terminal logs. Reject small talk or empty requests and never invent unstated facts. Set should_retain=false if the instruction only duplicates existing static host rules with no new project fact. Choose category from preference, tip, troubleshooting, note.
Gate 2 (Rule Hygiene): Forbid five categories in extracted_tips / extracted_preferences:
1. Trivial compliance.
2. One-off conversational nudges ("When the user says X -> do Y").
3. Duplicates of host static AGENTS.md rules or existing L0 rules (including cross-language English/Chinese equivalents).
4. Transient PIDs, temporary versions, or unconfirmed guesses.
5. Explicit scope=project vs global: single-project facts use scope=project (keep workspace, put details in rollout_summary, extracted_tips=[], extracted_preferences=[]); cross-project machine invariants use scope=global (workspace may be empty).
Gate 3 (Client Decoupling): Separate user intent/facts from the calling client. Use codex_only or agy_only strictly for client-private internals (e.g. ~/.codex/agents/*.toml, ~/.gemini/config/); otherwise use universal.
Gate 4 (Supersession & Revocation): Populate superseded_slugs with exact id (preferred) or slug only when explicitly correcting/replacing an active candidate (otherwise []). Populate revoked_rules only with verbatim existing summary rules (including continuation lines) to revoke (otherwise []).
""".strip()

_ACTIVE_REMEMBER_CONTRACT_ZH = """
第一关：判断 should_retain（尊重显式指令 + 宿主基线去重）。主动记忆须保留用户明确要求的新信息（包括显式要求记住、更正或废除的偏好、规则、设备配置与排障结论，无需额外终端日志即可保留；拒绝寒暄、常规 git commit 等无实质记忆指令，严禁编造指令未提及的事实）；重复宿主基线且无独立项目事实时 should_retain 为 false。category 必须从 preference、tip、troubleshooting、note 中选择。
第二关：严格禁止以下五类规则进入 extracted_tips 或 extracted_preferences：
1. 常识性服从，例如“采纳多个方案全部实现”“说其他别改就不改”。
2. 将单轮临时催促固化为规则；禁止使用“当用户说……时 -> ……”的表述。
3. 重复宿主 AGENTS.md 静态规则或现有 L0 规则（含中英文跨语种语义等价或近似规则）：已被覆盖的规则严禁重复填入 extracted_tips 或 extracted_preferences。
4. 将瞬时 PID、临时版本号或未经确认的假设固化为规则。
5. 明确填写 scope=project 或 global。单项目事实或细则设 scope=project（保留 workspace，内容写入 rollout_summary，extracted_tips 与 extracted_preferences 必须为 []）；跨项目的全机不变量或全局主机事实设 scope=global，workspace 可为空。
第三关：语义脱壳。分离持久的用户意图或事实与当次发起调用的客户端；只有纯粹配置某客户端私有内部机制（例如 ~/.codex/agents/*.toml、~/.gemini/config/）才分别设为 codex_only 或 agy_only，其余通用事项一律设为 universal；不要把调用来源等同于适用范围。
第四关：跨 Agent 泛化、项目下沉与显式更正/废除。仅在用户明确要求更正、替代旧记录时，从可替代活跃记录中选取精确 id（优先）或 slug 填入 superseded_slugs（否则为 []）；仅现有摘要中存在的旧规则填写 revoked_rules，原样包含续行（否则为 []）。
""".strip()

_CONSOLIDATION_CONTRACT_EN = """
Gate 1 (Thin L0 Router & 3-View Isolation): updated_l0_summary is the shared thin routing layer. Keep ## User Profile under 3 sentences. Keep each bullet in ## User preferences and ## General Tips to one crisp cross-project invariant (one topic per bullet; never stitch unrelated topics with semicolons; never repeat host static rules, trivial compliance, or generic recall CLI commands already provided by the outer <trimemory> container). Under ## What's in Memory, group into ### domain subsections with one-line pointers to MEMORY.md `# Task Group:` titles and core `runbooks/`. updated_l0_agy must include shared + AGY-only rules (zero Codex internals); updated_l0_codex must include shared + Codex-only rules (zero AGY internals). Keep User Profile and What's in Memory identical across all three views.
Gate 2 (Generalization & Project Sinking): Project-scoped rollout/troubleshooting/note records belong in L1 task groups, never promoted to global L0 rules. tips_list and preferences_list contain only universal cross-project rules. Copy extracted_tips / extracted_preferences verbatim to avoid near-duplicate rephrasing. Deduplicate by topic, replace obsolete status, and preserve all non-revoked protected rules and L1 task groups.
Gate 3 (Host Static Deduplication & Demotion Hygiene): Compare existing L0 views against provided host static rules (including cross-language English/Chinese equivalents). Remove rules already covered by host static instructions from updated_l0_* and copy the exact original L0 rule into host_duplicate_l0_rules (single-client coverage is migrated automatically to the uncovered client's overlay). Identify single-repo operational details, low-frequency narrow procedures, or dated snapshots in existing L0 that belong in an active L1 `# Task Group:`: remove them from updated_l0_* and emit demoted_l0_rules entries ({rule, target_group, l1_bullet}, setting l1_bullet="" only if already covered in L1). Never demote core cross-project safety invariants. Leave both fields [] when nothing qualifies; never fabricate rules or target groups.
Gate 4 (L1 Narrative Conservation & L1->L2 Link Integrity): Keep new/regular `# Task Group:` narratives high-density and <= 3000 chars (reusable architecture/constraints/troubleshooting anchors, no raw test logs). For already-overloaded groups (> 4000 chars), never slash prose during regular incremental consolidation (preserve >= 60% of existing prose; leave heavy compaction/splitting to --compact-group). Every group must end with `## Linked L2 Records` (or `## 关联 L2 档案` when preserving a Chinese handbook) listing relative `runbooks/`, `notes/`, `rollouts/` paths or `<slug>` (`<id>`) for SQLite-only records (read via `trimemory show "<id-or-slug>"`). Append newly merged records' source_file (or `<slug>` (`<id>`)) and never drop existing active links.
""".strip()

_CONSOLIDATION_CONTRACT_ZH = """
第一关：薄指针路由与跨端三视图隔离。updated_l0_summary 是 shared 薄路由层：User Profile 限 3 句以内，User preferences 与 General Tips 每条压缩为一句话跨项目硬红线（每条仅聚焦单一主题，禁止用分号把多个不相关主题缝合成长段落；禁止重复宿主静态 AGENTS.md 基线、常识性服从、单轮提醒或外层 `<trimemory>` 容器已自带的召回命令说明），What's in Memory 直接列出 ### 领域子节，每个 ### 项目子节仅用一行指向 MEMORY.md 对应的 `# Task Group:` 标题与核心 `runbooks/`，禁止在 L0 堆砌具体提交号、域名或单次流水账。
updated_l0_agy 必须完整包含共享内容与 AGY 专属内容，不得包含 Codex 内部细节；updated_l0_codex 必须完整包含共享内容与精简的 Codex 专属内容，不得包含 AGY 内部细节。User Profile 与 What's in Memory 在三份视图中保持跨端共享一致，所有客户端专属条目必须写入对应视图的 User preferences 或 General Tips 章节，根据已有视图和适用范围更新并保留仍有效的专属规则。
第二关：跨 Agent 泛化与项目下沉。项目 scoped 的 rollout、troubleshooting、note 只能合入 L1 对应章节，不得提升为全局规则；tips_list 与 preferences_list 只含适用所有客户端（universal）的跨项目持久规则。引用待合并记录的 extracted_tips 与 extracted_preferences 时保持原规则文本逐字一致，避免因微调措辞产生近似重复条目。按主题去重并替换过时状态，不追加陈旧变更流水账；保留未废除的既有受保护规则和 L1 Task Group，只在明确废除时移除。
第三关：宿主跨语种去重与单项目细则下沉治理。逐条比较现有 L0、现有 AGY L0、现有 Codex L0 与提供的宿主静态规则（含中英文跨语种语义等价或近似规则）：已被宿主覆盖的既有规则须从 updated_l0_* 中移除，并将原 L0 规则逐字复制到 host_duplicate_l0_rules（若仅单端宿主规则覆盖且原属共享规则，系统会自动迁移到未覆盖端的专属视图）；不得提升与宿主静态规则重复的新候选规则。
检查既有 L0 中的单仓库操作细节、低频单一场景细则或截至 YYYY-MM-DD 的时点快照；有对应活跃 L1 `# Task Group:` 时，从 updated_l0_* 中移除并输出 demoted_l0_rules：rule 为既有 L0 原文，target_group 为准确章节标题（不含 `# Task Group:` 前缀），l1_bullet 为待合并的精炼正文要点。只有所提供的 L1 正文已覆盖这些细节时，l1_bullet 才填写空串；不得下沉跨项目核心安全红线。host_duplicate_l0_rules 和 demoted_l0_rules 是本次语义治理的明确删除依据，其余旧规则仍受保护。无治理项时两字段均为 []，不得编造既有规则或目标章节。
第四关：L1 章节高密度守恒与 L1→L2 索引不断链。updated_l1_handbook 的每个 `# Task Group:` 章节须保持高信息密度，新建与常规章节正文控制在 <= 3000 字符（仅保留可复用架构/约束/排障锚点，禁止照抄长流水账或测试日志）；但对既有已超 4000 字符的超载章节，在常规增量归并模式下严禁擅自大幅删减（必须保留原正文 >= 60% 以上篇幅以遵守内容守恒门禁，仅做增量更新或小幅去重，大幅压缩/拆分子章留待 --compact-group 专项模式执行）；章节末尾必须保留 `## 关联 L2 档案`（或英文 `## Linked L2 Records`）小节，列出该主题对应的 `runbooks/`、`notes/`、`rollouts/` 相对路径，或无独立磁盘文件记录的 `<slug>` (`<id>`)（供 `trimemory show "<id-or-slug>"` 读取详情，优先用精确 id 消除重名 slug 歧义）；合并新记录时必须将其 source_file（无 source_file 时写入 `<slug>` (`<id>`)）追加到对应章节的引用小节，严禁丢失既有引用链。
""".strip()

_L1_INCREMENTAL_CLAUSE_EN = (
    'L1 uses section-scoped incremental merge: consult the full group directory to avoid duplicating titles, '
    'and output ONLY newly added or modified `# Task Group:` sections without repeating untouched groups. '
    'For pure global preference/tip updates, updated_l1_handbook may be "" to keep the existing handbook unchanged. '
    'Never empty an existing narrative or shrink it sharply without explicit revocation.'
)

_L1_INCREMENTAL_CLAUSE_ZH = (
    'L1 使用局部增量归并：参考完整章节目录避免重建同名章节，仅输出本轮新增或需要更新的完整 # Task Group: 章节，'
    '无需复述未受影响章节。只涉及全局 preference/tip 时，updated_l1_handbook 可为 ""，表示完全复用原手册。'
    '不得清空已有正文或无明确同章废除依据地大幅缩短正文。'
)

_L1_ALLOW_SHRINK_CLAUSE_EN = (
    "Explicit allow_shrink full-handbook compaction mode: input contains the entire existing L1 handbook; "
    "updated_l1_handbook MUST return the complete compacted handbook preserving every still-valid `# Task Group:` "
    "section (removing only explicitly obsolete sections or redundant prose; never return partial fragments or empty string)."
)

_L1_ALLOW_SHRINK_CLAUSE_ZH = (
    "当前为显式 allow_shrink 全量精简模式：输入包含完整现有 L1 手册，updated_l1_handbook 必须输出精简后的完整 L1 手册全文"
    "（完整保留所有仍有效、未被明确废除的 # Task Group: 章节与正文，仅删除明确过期废除的章节或冗余内容，严禁只输出增量片段或返回空串清空未废除手册）。"
)

_L1_COMPACT_GROUP_CLAUSE_TPL_EN = (
    "Single-group controlled compaction/splitting mode (target: `# Task Group: {title}`): input contains only the "
    "directory and this overloaded group; all other groups are byte-frozen and must NOT be repeated. "
    "Distill this group into one cleaner `# Task Group: {title}` or split it into 2..N focused `# Task Group:` "
    "sub-groups: each output group must have >= 200 net narrative chars, total net narrative >= 30% of original, "
    "and 100% of active L2 references must be preserved under each group's `## Linked L2 Records` / `## 关联 L2 档案`. "
    "If renamed or split, update `What's in Memory` routing in updated_l0_* accordingly."
)

_L1_COMPACT_GROUP_CLAUSE_TPL_ZH = (
    "当前为单章受控压缩/拆分模式（目标章节：`# Task Group: {title}`）：输入仅包含全量章节目录与该超载章节原文，其余章节已原位字节冻结，严禁复述其他章节。"
    "请将该超载章节去重提纯为单个同名 `# Task Group: {title}` 章节，或按子主题拆分为 2~N 个聚焦的新 `# Task Group:` 子章节："
    "每个输出章节净正文须 >= 200 字符、所有子章总净正文不低于原章 30%，且必须将原章节全部活跃 L2 档案引用 100% 完整分配保留到对应子章末尾的 `## 关联 L2 档案` 小节；"
    "若拆分为新标题，请同步更新 updated_l0_* 的 What's in Memory 路由引用。"
)

# Default module-level aliases
_STAGE1_EXTRACTION_CONTRACT = _STAGE1_EXTRACTION_CONTRACT_EN
_ACTIVE_REMEMBER_CONTRACT = _ACTIVE_REMEMBER_CONTRACT_EN
_CONSOLIDATION_CONTRACT = _CONSOLIDATION_CONTRACT_EN
_L1_INCREMENTAL_CLAUSE = _L1_INCREMENTAL_CLAUSE_EN
_L1_ALLOW_SHRINK_CLAUSE = _L1_ALLOW_SHRINK_CLAUSE_EN
_L1_COMPACT_GROUP_CLAUSE_TPL = _L1_COMPACT_GROUP_CLAUSE_TPL_EN


def _list_of_strings(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ProviderError("Invalid structured field: " + field)
    return [item.strip() for item in value if item.strip()]


def _merge_protected_section(old: str, proposed: str, heading: str, extra: list[str],
                             revoked_keys: set[str] | None = None, allow_shrink: bool = False) -> str:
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


def _l1_section_context(handbook: str, l0: str, dirty: list[MemoryRecord],
                        superseded: list[MemoryRecord]) -> tuple[str, set[str], list[str]]:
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


_RULE_STOP_WORDS = frozenset("the and for with use not only must use default always never".split())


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
        static = getattr(self, "_host_static_rules", [])
        by_view = getattr(self, "_host_static_rules_by_view", None)
        existing = getattr(self, "_existing_l0_rules", []) if include_existing else []
        if not static and not existing:
            return ""
        is_zh = self._effective_language() == "zh"
        sections: list[str] = []
        if by_view is not None and any(by_view.get(k) for k in ("shared", "agy", "codex")):
            shared_static = list(by_view.get("shared") or [])
            agy_static = list(by_view.get("agy") or [])
            codex_static = list(by_view.get("codex") or [])
            if shared_static:
                label = "宿主静态规则（双端通用）：\n" if is_zh else "Host static rules (shared across clients):\n"
                sections.append(label + "\n".join("- " + item for item in shared_static))
            if agy_static:
                label = "宿主静态规则（仅 AGY，不覆盖 Codex）：\n" if is_zh else "Host static rules (AGY only, does not cover Codex):\n"
                sections.append(label + "\n".join("- " + item for item in agy_static))
            if codex_static:
                label = "宿主静态规则（仅 Codex，不覆盖 AGY）：\n" if is_zh else "Host static rules (Codex only, does not cover AGY):\n"
                sections.append(label + "\n".join("- " + item for item in codex_static))
        elif static:
            label = "宿主静态规则：\n" if is_zh else "Host static rules:\n"
            sections.append(label + "\n".join("- " + item for item in static))
        if existing:
            label = "现有 L0 规则：\n" if is_zh else "Existing L0 rules:\n"
            sections.append(label + "\n".join("- " + item for item in existing))
        if stage == "stage2":
            header = (
                "去重参照基线（供比对判定 host_duplicate_l0_rules 与防止重复提升宿主已有规则）：\n"
                if is_zh
                else "Deduplication baseline (for identifying host_duplicate_l0_rules and avoiding re-promoting host rules):\n"
            )
        else:
            header = (
                "去重参照基线（凡与下方宿主静态规则或现有 L0 规则中英文语义等价或近似的规则，严禁重复提炼；"
                "若无新的独立项目事实，should_retain 设为 false）：\n"
                if is_zh
                else (
                    "Deduplication baseline (never re-extract rules semantically equivalent to the host static rules or "
                    "existing L0 rules below, across English/Chinese; if no new independent project facts exist, set should_retain=false):\n"
                )
            )
        return header + sanitize_secrets("\n".join(sections))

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
        lang = self._effective_language()
        if lang == "zh":
            system = (
                "你是跨 Agent 长期记忆提炼器。仅依据输入内容，使用简体中文生成满足 JSON Schema 的结构化结果，严格遵守四关契约。\n"
                + _STAGE1_EXTRACTION_CONTRACT_ZH
                + "\n提炼有证据、可复用的结论及被明确实测推翻旧记录的 superseded_slugs；slug 使用路径安全短名称。"
            )
        else:
            lang_rule = (
                "Write titles, summaries, and extracted rules in English."
                if lang == "en"
                else "Write titles, summaries, and extracted rules in the primary language of the session (e.g., English for English sessions, Simplified Chinese for Chinese sessions)."
            )
            system = (
                f"You are a cross-agent long-term memory extractor. Using only the provided input, produce a JSON object matching the JSON Schema and strictly follow the four gates. {lang_rule}\n"
                + _STAGE1_EXTRACTION_CONTRACT_EN
                + "\nExtract evidence-backed reusable conclusions and superseded_slugs for explicitly refuted candidates; use a path-safe ASCII short slug."
            )
        host_block = self._host_rules_prompt(stage="stage1", include_existing=True)
        if lang == "zh":
            candidate_block = (
                "\n同项目既有活跃记忆候选（仅当本轮实测明确推翻或使其失效时填写精确 id 或 slug 至 superseded_slugs）：\n"
                + sanitize_secrets(json.dumps(candidates, ensure_ascii=False))
                if candidates else ""
            )
            prior_block = (
                "\n同会话前序分段摘要（仅供上下文衔接，勿重复提炼前序分段已收录结论；若本段实测推翻前序假设，以本段实测为准）：\n"
                + sanitize_secrets("\n".join("- " + item for item in prior_summaries))
                if prior_summaries else ""
            )
            user = (
                (host_block + "\n\n" if host_block else "")
                + "来源：" + session.source_agent
                + "\n工作区：" + sanitize_secrets(session.workspace)
                + candidate_block
                + prior_block
                + "\n会话：\n" + render_turns_with_budget(session.turns)
            )
        else:
            candidate_block = (
                "\nActive same-project memory candidates (populate superseded_slugs with exact id or slug ONLY if refuted/obsoleted by live evidence in this session):\n"
                + sanitize_secrets(json.dumps(candidates, ensure_ascii=False))
                if candidates else ""
            )
            prior_block = (
                "\nPrior window summaries from the same session (for continuity only; do not re-extract already captured conclusions; newer verified evidence supersedes prior assumptions):\n"
                + sanitize_secrets("\n".join("- " + item for item in prior_summaries))
                if prior_summaries else ""
            )
            user = (
                (host_block + "\n\n" if host_block else "")
                + "Source: " + session.source_agent
                + "\nWorkspace: " + sanitize_secrets(session.workspace)
                + candidate_block
                + prior_block
                + "\nSession:\n" + render_turns_with_budget(session.turns)
            )
        return StrategyLLMRequest(system, user, STAGE1_SCHEMA, "stage1_extraction")

    def build_active_remember_request(self, instruction: str, *, workspace: str = "", source_agent: str = "manual", existing_l0_summary: str = "", active_candidates: list[dict[str, str]] | None = None) -> StrategyLLMRequest:
        lang = self._effective_language()
        if lang == "zh":
            system = (
                "你是跨 Agent 主动记忆规范化器。将用户明确要求立刻记住、修改或废除的指令转化为符合 JSON Schema 的简体中文结构化记录，严格遵守四关契约。\n"
                + _ACTIVE_REMEMBER_CONTRACT_ZH
            )
            host_block = self._host_rules_prompt(stage="remember", include_existing=True)
            user = (
                (host_block + "\n\n" if host_block else "")
                + "来源：" + source_agent
                + "\n工作区：" + sanitize_secrets(workspace)
                + "\n现有摘要：\n" + sanitize_secrets(existing_l0_summary)
                + "\n\n可替代的活跃记录：\n" + sanitize_secrets(json.dumps(active_candidates or [], ensure_ascii=False))
                + "\n\n用户指令：\n" + sanitize_secrets(instruction)
            )
        else:
            lang_rule = (
                "Write titles, summaries, and extracted rules in English."
                if lang == "en"
                else "Write titles, summaries, and extracted rules in the same language as the user instruction (e.g., English for English instructions, Simplified Chinese for Chinese instructions)."
            )
            system = (
                f"You are a cross-agent active memory normalizer. Convert the user's explicit instruction to remember, update, or revoke information into a JSON object matching the JSON Schema and strictly follow the four gates. {lang_rule}\n"
                + _ACTIVE_REMEMBER_CONTRACT_EN
            )
            host_block = self._host_rules_prompt(stage="remember", include_existing=True)
            user = (
                (host_block + "\n\n" if host_block else "")
                + "Source: " + source_agent
                + "\nWorkspace: " + sanitize_secrets(workspace)
                + "\nExisting L0 summary:\n" + sanitize_secrets(existing_l0_summary)
                + "\n\nActive replaceable candidates:\n" + sanitize_secrets(json.dumps(active_candidates or [], ensure_ascii=False))
                + "\n\nUser instruction:\n" + sanitize_secrets(instruction)
            )
        return StrategyLLMRequest(system, user, ACTIVE_STAGE1_SCHEMA, "active_remember")

    def build_runbook_promotion_request(
        self,
        records: list[MemoryRecord],
        *,
        slug_hint: str = "",
        title_hint: str = "",
    ) -> StrategyLLMRequest:
        lang = self._effective_language()
        if lang == "zh":
            system = (
                "你是运维手册（Runbook）提炼专家。仅依据给定的高频召回会话复盘、排障记录或笔记，浓缩出一份高信息密度、可直接执行、可长期复用的标准 Markdown 运维手册（`runbooks/<slug>/SKILL.md`），生成符合 JSON Schema 的简体中文结构化结果。\n"
                "要求：\n"
                "1. `runbook_markdown` 必须以 `# <清晰标题>` 开头，包含以下结构化章节：`## 适用场景与触发条件`、`## 前置检查`、`## 标准操作步骤`、`## 常见故障与回滚边界`、`## 证据与参考来源`。\n"
                "2. 只保留经实测验证过的命令、路径、配置项与排障判据，去除单次会话的寒暄、临时 PID、猜测与无关流水账；严禁编造源记录中不存在的命令或事实。\n"
                "3. `slug` 必须是纯 ASCII 小写字母、数字与连字符组成的路径安全短名（如 `service-latency-diagnosis`）。\n"
                "4. `summary` 用 1~2 句话概括该 Runbook 解决的问题、适用条件与核心产出。\n"
                "5. `applicability` 仅当内容完全依赖单一客户端私有机制时设 `agy_only`/`codex_only`，否则设 `universal`。"
            )
        else:
            lang_rule = (
                "Write the runbook in English."
                if lang == "en"
                else "Write the runbook in the primary language of the source records (English or Simplified Chinese)."
            )
            system = (
                f"You are a technical runbook distillation specialist. Using only the provided frequently-recalled records, distill a high-density, executable, reusable Markdown runbook (`runbooks/<slug>/SKILL.md`) matching the JSON Schema. {lang_rule}\n"
                "Requirements:\n"
                "1. Start `runbook_markdown` with `# <Clear Title>` and include structured sections for Scope & Triggers, Pre-checks, Step-by-Step Procedure, Common Failures & Rollback, and Evidence / Source References.\n"
                "2. Keep only verified commands, paths, settings, and diagnostic signals. Strip chatter, transient PIDs, and speculation; never fabricate commands or facts absent from the source records.\n"
                "3. `slug` must be a path-safe ASCII lowercase kebab-case identifier (e.g. `service-latency-diagnosis`).\n"
                "4. `summary` describes the problem, scope, and outcome in 1-2 sentences.\n"
                "5. Set `applicability` to `agy_only`/`codex_only` only if strictly bound to one client's private mechanism; otherwise `universal`."
            )
        payload = [
            {
                "id": r.id,
                "slug": r.slug,
                "category": r.category,
                "title": r.title,
                "workspace": r.workspace,
                "applicability": r.applicability,
                "recall_count": r.recall_count,
                "tags": r.tags,
                "source_file": r.source_file,
                "summary": r.summary,
                "raw_memory": "" if r.raw_memory.lstrip().startswith("{") else r.raw_memory[:8000],
            }
            for r in records
        ]
        hints = []
        if title_hint.strip():
            hints.append(("建议标题：" if lang == "zh" else "Suggested title: ") + title_hint.strip())
        if slug_hint.strip():
            hints.append(("建议 slug：" if lang == "zh" else "Suggested slug: ") + slug_hint.strip())
        user = (
            ("\n".join(hints) + "\n\n" if hints else "")
            + ("待晋升的高频源记录：\n" if lang == "zh" else "Frequently-recalled source records to promote:\n")
            + sanitize_secrets(json.dumps(payload, ensure_ascii=False))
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

    def run_consolidation(self, *, provider: LLMProvider, dirty_records: list[MemoryRecord], current_l0_summary: str, current_l1_handbook: str, mode: str = "batch_daily", superseded_records: list[MemoryRecord] | None = None, passive_superseded_records: list[MemoryRecord] | None = None, revoked_rules: list[str] | None = None, allow_shrink: bool = False, compact_group: str | None = None) -> ConsolidationPatch:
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
        is_zh = lang == "zh"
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
            effective_l1_input = (
                ("全量活跃 L1 章节目录（仅索引）：\n" if is_zh else "Active L1 group directory (index only):\n")
                + json.dumps(directory_c, ensure_ascii=False)
                + ("\n\n待受控压缩/拆分的目标超载章节原文：\n" if is_zh else "\n\nTarget overloaded group to compact or split:\n")
                + current_l1_handbook[compact_target.start:compact_target.end]
            )
            affected_titles = {compact_target.title.casefold()}
            revoked_groups = [compact_target.title]
            l1_clause = (
                _L1_COMPACT_GROUP_CLAUSE_TPL_ZH if is_zh else _L1_COMPACT_GROUP_CLAUSE_TPL_EN
            ).format(title=compact_target.title)
        else:
            l1_context, affected_titles, revoked_groups = _l1_section_context(
                current_l1_handbook, current_l0_summary, dirty_records, all_l2_superseded
            )
            effective_l1_input = current_l1_handbook if allow_shrink else l1_context
            if is_zh:
                l1_clause = _L1_ALLOW_SHRINK_CLAUSE_ZH if allow_shrink else _L1_INCREMENTAL_CLAUSE_ZH
            else:
                l1_clause = _L1_ALLOW_SHRINK_CLAUSE_EN if allow_shrink else _L1_INCREMENTAL_CLAUSE_EN

        # Semantic coverage needs actual prose, capped and pruned to groups overlapping Tier-2 candidates.
        l0_blocks = [
            block
            for summary in (current_l0_summary, *previous_views.values())
            for heading in ("General Tips", "User preferences")
            for block in section_rule_blocks(summary, heading)
        ]
        use_dedup_schema = _has_near_duplicate_l0_rules(l0_blocks)
        if is_zh:
            dedup_prompt_note = (
                "\n若现有 L0 内部存在语义高度重合或转义变体的重复规则，保留表述最干净准确的一条至 updated_l0_*，"
                "并将被归并移除的重复旧规则与保留规则成对填入 merged_l0_duplicates（removed_rule 与 kept_rule 须词元高度重合且 kept_rule 留存于新 L0）；无则填 []。"
                if use_dedup_schema
                else ""
            )
            system = (
                "你是跨 Agent 长期记忆归并器。仅依据输入上下文，使用简体中文生成满足 JSON Schema 的归并结果，严格遵守四关契约。\n"
                + _CONSOLIDATION_CONTRACT_ZH + dedup_prompt_note + "\n" + l1_clause
            )
        else:
            dedup_prompt_note = (
                "\nIf existing L0 contains near-duplicate or escape-variant rules, keep the cleanest accurate rule in updated_l0_* "
                "and list each merged pair in merged_l0_duplicates ({removed_rule, kept_rule}, with high token overlap and kept_rule present in updated L0); otherwise []."
                if use_dedup_schema
                else ""
            )
            lang_rule = (
                "Write updated summaries, rules, and handbook narratives in English."
                if lang == "en"
                else "Write updated summaries, rules, and handbook narratives in the primary language of the existing handbook and incoming records (e.g., English or Simplified Chinese), while preserving canonical English L0 section headings (`## User Profile`, `## User preferences`, `## General Tips`, `## What's in Memory`, `# Task Group:`)."
            )
            system = (
                f"You are a cross-agent long-term memory consolidator. Using only the provided context, produce a JSON object matching the JSON Schema and strictly follow the four gates. {lang_rule}\n"
                + _CONSOLIDATION_CONTRACT_EN + dedup_prompt_note + "\n" + l1_clause
            )
        has_l0_rules = bool(l0_blocks)
        hygiene_context: list[dict[str, str]] = []
        overloaded_titles: set[str] = set()
        if has_l0_rules and not allow_shrink and compact_target is None:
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
        host_block = self._host_rules_prompt(stage="stage2", include_existing=False)
        user = (
            (host_block + "\n\n" if host_block else "")
            + "模式：" + mode
            + "\n现有 L0：\n" + current_l0_summary
            + ("\n\n现有 AGY L0：\n" + previous_views["agy"] if previous_views.get("agy") else "")
            + ("\n\n现有 Codex L0：\n" + previous_views["codex"] if previous_views.get("codex") else "")
            + "\n\n现有 L1：\n" + effective_l1_input
            + ("\n\nL0 下沉参照：活跃 L1 正文（只读参照，无需复述未变章节）：\n"
               + json.dumps(hygiene_context, ensure_ascii=False) if hygiene_context else "")
            + ("\n\n已明确废除/替代的旧记录：\n" + json.dumps(superseded_payload, ensure_ascii=False) if superseded_payload else "")
            + ("\n\n已明确废除的摘要规则：\n" + json.dumps(revoked_rules, ensure_ascii=False) if revoked_rules else "")
            + "\n\n待合并记录：\n" + json.dumps(records, ensure_ascii=False)
        )
        req_schema = CONSOLIDATION_DEDUP_SCHEMA if use_dedup_schema else CONSOLIDATION_SCHEMA
        raw = provider.generate_structured(system_prompt=system, user_prompt=sanitize_secrets(user), json_schema=req_schema, schema_name="memory_consolidation")
        if not isinstance(raw, dict):
            raise ProviderError("Invalid consolidation output")
        l0 = raw.get("updated_l0_summary")
        l1 = raw.get("updated_l1_handbook")
        if not isinstance(l0, str) or not isinstance(l1, str) or (not allow_shrink and current_l0_summary.strip() and not l0.strip()):
            raise ProviderError("Consolidation returned empty or invalid documents")

        compact_new_titles: list[str] = []
        compact_is_split_renamed = False
        if compact_target is not None:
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
            validate_l1_narratives(current_l1_handbook, l1, group_statuses=statuses,
                                  revoked_groups=revoked_groups, require_all_active=True)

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
        by_view = getattr(self, "_host_static_rules_by_view", None)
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

        views = {}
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
        return ConsolidationPatch(updated_l0_summary=l0, updated_l1_handbook=l1,
                                  updated_l0_agy=views["agy"], updated_l0_codex=views["codex"],
                                  tips_list=section_rule_blocks(l0, "General Tips"),
                                  preferences_list=section_rule_blocks(l0, "User preferences"),
                                  changelog=changelog, processed_ids=[record.id for record in dirty_records],
                                  rescoping_revoked=sorted(rescoping), revoked_l1_groups=revoked_groups)

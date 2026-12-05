from __future__ import annotations

import json
from typing import Any

from trimemory.adapters import render_turns_with_budget, sanitize_secrets
from trimemory.models import CanonicalSession, MemoryRecord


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


def build_host_rules_prompt(
    static: list[str],
    by_view: dict[str, list[str]] | None,
    existing_l0_rules: list[str],
    *,
    lang: str,
    stage: str = "stage1",
    include_existing: bool = False,
) -> str:
    """Render host static baseline and optional existing L0 rules for Stage-1 or Stage-2 prompts."""
    existing = existing_l0_rules if include_existing else []
    if not static and not existing:
        return ""
    is_zh = lang == "zh"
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


def build_stage1_prompts(
    session: CanonicalSession,
    *,
    lang: str,
    host_block: str,
    candidates: list[dict[str, str]] | None,
    prior_summaries: list[str],
) -> tuple[str, str]:
    """Build `(system_prompt, user_prompt)` for Stage-1 passive extraction."""
    if lang == "zh":
        system = (
            "你是跨 Agent 长期记忆提炼器。仅依据输入内容，使用简体中文生成满足 JSON Schema 的结构化结果，严格遵守四关契约。\n"
            + _STAGE1_EXTRACTION_CONTRACT_ZH
            + "\n提炼有证据、可复用的结论及被明确实测推翻旧记录的 superseded_slugs；slug 使用路径安全短名称。"
        )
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
    return system, user


def build_active_remember_prompts(
    instruction: str,
    *,
    lang: str,
    host_block: str,
    workspace: str,
    source_agent: str,
    existing_l0_summary: str,
    active_candidates: list[dict[str, str]] | None,
) -> tuple[str, str]:
    """Build `(system_prompt, user_prompt)` for active remember normalization."""
    if lang == "zh":
        system = (
            "你是跨 Agent 主动记忆规范化器。将用户明确要求立刻记住、修改或废除的指令转化为符合 JSON Schema 的简体中文结构化记录，严格遵守四关契约。\n"
            + _ACTIVE_REMEMBER_CONTRACT_ZH
        )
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
        user = (
            (host_block + "\n\n" if host_block else "")
            + "Source: " + source_agent
            + "\nWorkspace: " + sanitize_secrets(workspace)
            + "\nExisting L0 summary:\n" + sanitize_secrets(existing_l0_summary)
            + "\n\nActive replaceable candidates:\n" + sanitize_secrets(json.dumps(active_candidates or [], ensure_ascii=False))
            + "\n\nUser instruction:\n" + sanitize_secrets(instruction)
        )
    return system, user


def build_runbook_promotion_prompts(
    records: list[MemoryRecord],
    *,
    lang: str,
    slug_hint: str = "",
    title_hint: str = "",
) -> tuple[str, str]:
    """Build `(system_prompt, user_prompt)` for L2-to-Runbook promotion."""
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
    return system, user


def build_consolidation_l1_clause(
    *,
    lang: str,
    allow_shrink: bool,
    compact_target_title: str | None = None,
) -> str:
    """Return the L1 mode clause (compact_group, allow_shrink, or incremental) in the active language."""
    is_zh = lang == "zh"
    if compact_target_title is not None:
        return (
            _L1_COMPACT_GROUP_CLAUSE_TPL_ZH if is_zh else _L1_COMPACT_GROUP_CLAUSE_TPL_EN
        ).format(title=compact_target_title)
    if is_zh:
        return _L1_ALLOW_SHRINK_CLAUSE_ZH if allow_shrink else _L1_INCREMENTAL_CLAUSE_ZH
    return _L1_ALLOW_SHRINK_CLAUSE_EN if allow_shrink else _L1_INCREMENTAL_CLAUSE_EN


def build_compact_group_l1_input(
    directory: list[dict[str, Any]],
    target_group_text: str,
    *,
    lang: str,
) -> str:
    """Render the directory-plus-single-group input payload for `--compact-group` consolidation."""
    is_zh = lang == "zh"
    return (
        ("全量活跃 L1 章节目录（仅索引）：\n" if is_zh else "Active L1 group directory (index only):\n")
        + json.dumps(directory, ensure_ascii=False)
        + ("\n\n待受控压缩/拆分的目标超载章节原文：\n" if is_zh else "\n\nTarget overloaded group to compact or split:\n")
        + target_group_text
    )


def build_consolidation_prompts(
    *,
    lang: str,
    mode: str,
    current_l0_summary: str,
    previous_views: dict[str, str],
    effective_l1_input: str,
    l1_clause: str,
    hygiene_context: list[dict[str, str]],
    superseded_payload: list[dict[str, Any]],
    revoked_rules: list[str] | None,
    records: list[dict[str, Any]],
    host_block: str,
    use_dedup_schema: bool,
) -> tuple[str, str]:
    """Build `(system_prompt, user_prompt)` for Stage-2 memory consolidation."""
    is_zh = lang == "zh"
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
    return system, user

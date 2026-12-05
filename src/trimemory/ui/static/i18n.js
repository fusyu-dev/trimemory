/* TriMemory Web UI — Bilingual EN / ZH i18n helper (zero dependencies) */
(function (root) {
  const STORAGE_KEY = 'trimemory_lang';

  function normalizeLang(val) {
    const s = String(val || '').trim().toLowerCase();
    if (s.startsWith('zh')) return 'zh';
    if (s.startsWith('en')) return 'en';
    return '';
  }

  function detectInitialLang() {
    if (typeof root.__TRIMEMORY_DEFAULT_LANG__ === 'string') {
      const forced = normalizeLang(root.__TRIMEMORY_DEFAULT_LANG__);
      if (forced) return forced;
    }
    try {
      if (typeof localStorage !== 'undefined') {
        const saved = normalizeLang(localStorage.getItem(STORAGE_KEY));
        if (saved) return saved;
      }
    } catch (e) {}
    try {
      if (typeof navigator !== 'undefined' && navigator.language) {
        return normalizeLang(navigator.language) || 'en';
      }
    } catch (e) {}
    return 'en';
  }

  let currentLang = detectInitialLang();

  const DICT = {
    en: {
      'page.title': 'TriMemory · Local Three-Tier Memory Workbench',
      'brand.sub': 'L0 · L1 · L2',
      'nav.group': 'Views',
      'nav.explorer': 'Memory Tree',
      'nav.explorer.title': 'Browse L0 / L1 / L2 hierarchy (Shortcut 1)',
      'nav.memories': 'Search & Edit',
      'nav.memories.title': 'Cross-tier search, create and edit (Shortcut 2 or ⌘K)',
      'nav.rules': 'Core Rules (L0)',
      'nav.rules.title': 'Manage L0 invariant rules and sync targets (Shortcut 3)',
      'nav.privacy': 'Schedule & Audit',
      'nav.privacy.title': 'Scan interval · Daily consolidation · Audit · Privacy (Shortcut 4)',
      'sidebar.dataDir': 'Data Directory',
      'sidebar.onlineTitle': 'Local Markdown + SQLite FTS5 online',
      'sidebar.homeTitle': 'Plain-text Markdown + SQLite index',

      'explorer.title': 'Memory Tree',
      'explorer.sub': 'Inspect physical files across L0 routing → L1 handbooks → L2 records',
      'explorer.historyBtn': 'History / Diff',
      'explorer.historyTitle': 'Inspect recent consolidation summaries and snapshot diffs in index/.backups/',
      'explorer.searchBtn': 'Search',
      'explorer.newBtn': '+ New L2 Memory',
      'tier.l0.head': 'Routing Overview',
      'tier.l0.title': 'Shared base + client-specific L0 rule views, synced into managed blocks',
      'tier.l1.head': 'Topic Handbooks',
      'tier.l1.title': 'MEMORY.md with consolidated # Task Group project sections',
      'tier.l2.head': 'Raw Records',
      'tier.l2.title': 'Individual Markdown documents and runbook packages on disk',
      'l0.shared': 'Shared Base',
      'l0.sharedTag': 'Shared',
      'l0.agyTag': 'Compiled',
      'l0.codex': 'Codex Preview',
      'l0.codexTag': 'Local Only',
      'explorer.treeTitle': 'L0 Tree',
      'explorer.refresh': 'Refresh',
      'explorer.filterPh': 'Filter nodes or paths in this tier…',
      'explorer.loading': 'Loading…',
      'explorer.sourceBtn': 'Source',
      'explorer.sourceTitle': 'Toggle rendered Markdown preview vs raw text',
      'explorer.copyBtn': 'Copy',
      'explorer.copyTitle': 'Copy current document text',

      'memories.title': 'Search & Edit',
      'memories.sub': 'Hybrid FTS5 + CJK/symbol search with workspace affinity, grouped by L1 & L2',
      'memories.searchPh': 'Search title, content keywords, or symbols (e.g. proxy, C++, launchd)…',
      'memories.wsPh': 'Filter by workspace path (optional)…',
      'memories.reset': 'Reset',
      'filter.tier.all': 'Tier: All (L1 + L2)',
      'filter.tier.l1': 'L1 Handbook Groups Only',
      'filter.tier.l2': 'L2 Raw Records Only',
      'filter.cat.all': 'Category: All',
      'filter.cat.preference': 'Preference (L2)',
      'filter.cat.tip': 'Engineering Tip (L2)',
      'filter.cat.troubleshooting': 'Troubleshooting (L2)',
      'filter.cat.runbook': 'Runbook (L2)',
      'filter.cat.rollout': 'Session Rollout (L2)',
      'filter.cat.note': 'Quick Note (L2)',
      'filter.cat.task_group': 'Task Group (L1)',
      'filter.agent.all': 'Source: All',
      'filter.agent.stage2': 'Stage-2 Consolidation',
      'filter.agent.manual': 'Manual',
      'filter.scope.all': 'Scope: All',
      'filter.scope.forAgy': 'Visible in AGY',
      'filter.scope.forCodex': 'Visible in Codex',
      'filter.scope.universal': 'Universal',
      'filter.scope.agyOnly': 'AGY Only',
      'filter.scope.codexOnly': 'Codex Only',
      'filter.scope.unknown': 'Unreviewed (unknown)',
      'filter.status.active': 'Status: Active',
      'filter.status.archived': 'Status: Archived',
      'filter.status.all': 'Status: All',
      'memories.coldBanner': 'Filtering 30-day zero-recall cold records',
      'memories.exitSpecial': 'Exit Filter',
      'memories.results': 'Matches',
      'memories.editorTitle': 'Memory Details',
      'memories.attachLabel': 'Attach to L1 Group:',
      'memories.attachBtn': 'Attach Link',
      'memories.readonlyHtml': '<strong>L1 Shared Handbook Section (Read-Only)</strong> · Maintained by Stage-2 consolidation and cannot be edited or deleted outside <code>MEMORY.md</code>; archive it below if obsolete.',
      'editor.title': 'Title',
      'editor.titlePh': 'One-line summary, e.g. Fix SQLite WAL lock contention during backup',
      'editor.cat': 'Category (Directory)',
      'editor.cat.note': 'Note (L2 · notes/)',
      'editor.cat.troubleshooting': 'Troubleshooting (L2 · notes/)',
      'editor.cat.preference': 'Preference (L2 · notes/)',
      'editor.cat.tip': 'Engineering Tip (L2 · notes/)',
      'editor.cat.runbook': 'Runbook (L2 · runbooks/<slug>/SKILL.md)',
      'editor.cat.rollout': 'Rollout (L2 · rollouts/)',
      'editor.cat.task_group': 'Task Group (L1 · MEMORY.md · Read-Only)',
      'editor.scope': 'Client Scope',
      'editor.scope.universal': 'Universal (default)',
      'editor.scope.agyOnly': 'Antigravity Only',
      'editor.scope.codexOnly': 'Codex Only',
      'editor.scope.unknown': 'Unreviewed (unknown)',
      'editor.scopeHintHtml': '<code>unknown</code> stays searchable but is not auto-promoted to L0.',
      'editor.ws': 'Workspace Path (optional)',
      'editor.wsPh': '/Users/you/workspace/my-project',
      'editor.wsHint': 'Routes to the matching L1 group and boosts search affinity.',
      'editor.tags': 'Tags (comma-separated, optional)',
      'editor.tagsPh': 'macos, sqlite, networking',
      'editor.body': 'Content (Markdown)',
      'editor.bodyPh': 'Record context, root cause, verified commands, or caveats…',
      'editor.save': 'Save Changes',
      'editor.cancelNew': 'Cancel',
      'editor.promote': 'Promote to Runbook',
      'editor.promoteTitle': 'Use Stage-2 to distill this record into a reusable runbooks/<slug>/SKILL.md',
      'editor.archive': 'Archive',
      'editor.delete': 'Delete Permanently',

      'rules.title': 'Core Rules (L0)',
      'rules.sub': 'Single-source compilation from Shared Base + Client-Specific Overlays',
      'rules.helpBtn': 'How It Works',
      'rules.rawModeBtn': 'Switch to Bulk Text',
      'rules.help1Html': '<strong>Single-Source Compilation</strong>Shared Base + client overlays deterministically compile into AGY and Codex views with zero drift.',
      'rules.help2Html': '<strong>Rule Placement</strong>Put cross-agent invariants in Shared Base; put client-specific internals in AGY Only or Codex Only.',
      'rules.help3Html': '<strong>Safe Managed-Block Sync</strong>Saves only update the <code>&lt;!-- BEGIN TRIMEMORY --&gt;</code> block (backed up to <code>sync/backups/</code> first).',
      'rules.targetsLabel': 'Enabled Sync Targets:',
      'rules.viewDocBtn': 'Open Full L0 in Tree →',
      'rules.tab.shared': 'Shared Base',
      'rules.tab.editable': 'Editable',
      'rules.tab.agyOnly': 'AGY Overlay',
      'rules.tab.codexOnly': 'Codex Overlay',
      'rules.tab.localReady': 'Local Ready',
      'rules.tab.agyPreview': 'AGY Compiled',
      'rules.tab.codexPreview': 'Codex Compiled',
      'rules.tab.readonly': 'Read-Only',
      'rules.docBadge': 'Editable Rule Source',
      'rules.tipsTitleHtml': 'Engineering Tips <code>## General Tips</code>',
      'rules.tipsSub': 'Invariants for code edits, testing, safety redlines, and deployment checks',
      'rules.addTipPh': 'Add a new top-level engineering tip and press Enter…',
      'rules.addBtn': 'Add',
      'rules.rawHint': 'One top-level rule per line; lines indented with 2 spaces attach as sub-bullets.',
      'rules.tipsRawPh': 'One engineering tip per line…',
      'rules.prefsTitleHtml': 'User Preferences <code>## User preferences</code>',
      'rules.prefsSub': 'Response style, language habits, workflow and environment preferences',
      'rules.addPrefPh': 'Add a new top-level preference and press Enter…',
      'rules.prefsRawPh': 'One user preference per line…',
      'rules.dirtyClean': '✓ Rules saved and in sync with disk',
      'rules.saveSubhint': 'Host instruction files are backed up to sync/backups/ before updating managed blocks.',
      'rules.saveBtn': 'Save & Sync Targets',

      'privacy.title': 'Schedule, Audit & Privacy',
      'privacy.sub': 'Manage macOS launchd automation, cross-tier link integrity, and session opt-out',
      'ops.scanTitle': '1. Scan Idle Sessions → L2',
      'ops.scanDesc': 'Extract reusable findings from idle conversations into L2 records.',
      'ops.scanBtn': 'Scan Now',
      'ops.consTitle': '2. Consolidate L2 → L1/L0',
      'ops.consDesc': 'Distill pending L2 changes into MEMORY.md and L0 routing immediately.',
      'ops.consPreviewBtn': 'Preview Diff',
      'ops.consPreviewTitle': 'Dry-run consolidation with safety gates and line-level diff',
      'ops.consBtn': 'Consolidate Now',
      'ops.syncTitle': '3. Sync L0 → Host Targets',
      'ops.syncDesc': 'Refresh managed instruction blocks in configured AGENTS.md targets.',
      'ops.syncBtn': 'Sync Instructions',
      'ops.reindexTitle': '4. Rebuild SQLite Index',
      'ops.reindexDesc': 'Re-sync FTS5 index after manually editing Markdown files on disk.',
      'ops.reindexBtn': 'Reindex',

      'sched.title': 'Automation Schedule & Memory Language',
      'sched.subHtml': 'Saved to <code>config.json</code> and hot-reloaded into macOS <code>launchd</code> agents',
      'sched.loading': 'Loading…',
      'sched.stage1Title': 'Stage-1 · Session Scan (→ L2)',
      'sched.scanInterval': 'Background Scan Interval',
      'sched.minUnit': 'min / run (5 ~ 1440)',
      'sched.idleThreshold': 'Idle Threshold (avoids mid-chat extraction)',
      'sched.minutes': 'min',
      'sched.stage2Title': 'Stage-2 · Daily Consolidation (L2 → L1 & L0)',
      'sched.tipHtml': '<strong>On-demand (<code>--if-dirty</code>):</strong> Runs only when new/modified L2 records or pending sync exist; zero LLM calls when clean.',
      'sched.consTime': 'Daily Consolidation Time (24-hour)',
      'sched.langLabel': 'Memory Output Language (Stage-1 / Stage-2)',
      'sched.langAuto': 'Auto (match session language)',
      'sched.langEn': 'English',
      'sched.langZh': 'Simplified Chinese',
      'sched.saveBtn': 'Save & Reload Schedule',

      'audit.title': 'Health Audit & Recall Heat',
      'audit.sub': 'Zero-LLM verification of L0→L1→L2 links, attachable orphans, bloated groups, and recall counts',
      'audit.checking': 'Checking…',
      'audit.unscoped': 'Include high-confidence unscoped orphans',
      'audit.fixBtn': 'Auto-Fix Links & Orphans',
      'audit.purgePreviewBtn': 'Purge / Prune Preview',
      'audit.purgePreviewTitle': 'Dry-run preview for noise cleanup, stale session pruning, and cold archive',
      'audit.evalSearchBtn': 'Search Recall Check',
      'audit.evalSearchTitle': 'Zero-LLM read-only FTS5 Recall@5 & MRR self-check',
      'audit.loading': 'Loading hierarchy references and recall stats…',

      'sessions.title': 'Tracked Sessions & Privacy Opt-Out',
      'sessions.subHtml': 'Sessions with <code>#nomem</code> or excluded below purge uncommitted drafts immediately and are skipped permanently; internal subagents are auto-filtered.',
      'sessions.tab.all': 'All',
      'sessions.tab.failed': 'Failed / Backoff',
      'sessions.tab.ignored': 'Excluded',
      'sessions.tab.normal': 'Tracking',
      'sessions.tab.skipped': 'Auto-Skipped',

      'history.title': 'Consolidation History & Snapshot Diff',
      'history.subHtml': 'Compare <code>index/.backups/</code> pre-consolidation snapshots against current files (read-only)',
      'history.close': 'Close (Esc)',
      'history.baseline': 'Baseline Snapshot:',
      'history.loading': 'Loading consolidation snapshots…',
      'preview.title': 'Governance Preview',
      'preview.sub': 'Dry-run preview with zero disk writes; review before applying',
      'preview.apply': 'Confirm & Apply',
      'preview.loading': 'Generating preview…',
    },
    zh: {
      'page.title': 'TriMemory · 本地三级记忆工作台',
      'brand.sub': 'L0 · L1 · L2',
      'nav.group': '工作视图',
      'nav.explorer': '记忆分层树',
      'nav.explorer.title': '按 L0 / L1 / L2 逐层浏览 (快捷键 1)',
      'nav.memories': '搜索与编辑',
      'nav.memories.title': '跨层检索、新建与修改 (快捷键 2 或 ⌘K)',
      'nav.rules': '核心规则 (L0)',
      'nav.rules.title': '管理 L0 常驻准则与同步目标 (快捷键 3)',
      'nav.privacy': '采集调度与治理',
      'nav.privacy.title': '提取间隔 · 汇总时刻 · 健康巡检 · 隐私排除 (快捷键 4)',
      'sidebar.dataDir': '数据存储目录',
      'sidebar.onlineTitle': '本地存储与 SQLite FTS5 在线',
      'sidebar.homeTitle': '本地明文 Markdown + SQLite 索引',

      'explorer.title': '记忆分层树',
      'explorer.sub': '按 L0 常驻路由 → L1 主题手册 → L2 原始档案逐层检视物理结构',
      'explorer.historyBtn': '变更历史 / Diff',
      'explorer.historyTitle': '查看最近归并摘要与 index/.backups/ 快照行级 Diff',
      'explorer.searchBtn': '跨层搜索',
      'explorer.newBtn': '＋ 新建 L2 记忆',
      'tier.l0.head': '常驻路由总览',
      'tier.l0.title': '维护跨端通用底座与客户端专属规则视图，按已配置目标同步受控指令块',
      'tier.l1.head': '主题经验手册',
      'tier.l1.title': '主文档为 MEMORY.md，下辖每日自动归并浓缩的 # Task Group 项目章节',
      'tier.l2.head': '原始单篇档案',
      'tier.l2.title': '按物理目录存放原始单篇 Markdown 与运维手册包，支持新建与修改',
      'l0.shared': '跨端通用底座',
      'l0.sharedTag': '共享主干',
      'l0.agyTag': '合成视图',
      'l0.codex': 'Codex 预览',
      'l0.codexTag': '仅本地预览',
      'explorer.treeTitle': 'L0 结构树',
      'explorer.refresh': '刷新',
      'explorer.filterPh': '过滤当前层级节点或路径…',
      'explorer.loading': '正在加载…',
      'explorer.sourceBtn': '源码',
      'explorer.sourceTitle': '切换排版预览与纯文本源码',
      'explorer.copyBtn': '复制',
      'explorer.copyTitle': '复制当前视图正文',

      'memories.title': '跨层搜索与编辑',
      'memories.sub': '支持双字中文、符号与路径亲和度检索，按 L1 章节与 L2 目录归组',
      'memories.searchPh': '搜索标题、正文关键词或符号（如：代理、C++、launchd）…',
      'memories.wsPh': '按项目目录路径过滤（可选）…',
      'memories.reset': '重置',
      'filter.tier.all': '层级：全部 (L1 + L2)',
      'filter.tier.l1': '仅 L1 手册子章节',
      'filter.tier.l2': '仅 L2 原始单篇',
      'filter.cat.all': '分类：全部',
      'filter.cat.preference': '个人偏好 (L2)',
      'filter.cat.tip': '工程准则 (L2)',
      'filter.cat.troubleshooting': '排障经验 (L2)',
      'filter.cat.runbook': '运维手册 (L2)',
      'filter.cat.rollout': '会话复盘 (L2)',
      'filter.cat.note': '随手笔记 (L2)',
      'filter.cat.task_group': '主题章节 (L1)',
      'filter.agent.all': '来源：全部',
      'filter.agent.stage2': 'Stage-2 归并',
      'filter.agent.manual': '手动创建',
      'filter.scope.all': '范围：全部',
      'filter.scope.forAgy': 'AGY 检索可见',
      'filter.scope.forCodex': 'Codex 检索可见',
      'filter.scope.universal': '双端通用 (universal)',
      'filter.scope.agyOnly': '仅 Antigravity 专属',
      'filter.scope.codexOnly': '仅 Codex 专属',
      'filter.scope.unknown': '未审核 (unknown)',
      'filter.status.active': '状态：生效中',
      'filter.status.archived': '状态：已归档',
      'filter.status.all': '状态：全部',
      'memories.coldBanner': '正在筛选 30 天零召回冷档案',
      'memories.exitSpecial': '退出专项筛选',
      'memories.results': '匹配结果',
      'memories.editorTitle': '编辑记忆详情',
      'memories.attachLabel': '挂载至 L1 章节：',
      'memories.attachBtn': '挂载引用',
      'memories.readonlyHtml': '<strong>L1 共享主手册子章节（只读）</strong> · 由每日自动归并维护，不支持脱离 <code>MEMORY.md</code> 单独手改或删除；若主题已过时可点击下方「归档停用」。',
      'editor.title': '标题',
      'editor.titlePh': '一句话概括经验结论，例如：修复 SQLite WAL 备份锁竞争',
      'editor.cat': '记忆分类（物理目录）',
      'editor.cat.note': '随手笔记（L2 · notes/）',
      'editor.cat.troubleshooting': '排障经验（L2 · notes/）',
      'editor.cat.preference': '个人偏好（L2 · notes/）',
      'editor.cat.tip': '工程准则（L2 · notes/）',
      'editor.cat.runbook': '运维手册（L2 · runbooks/<名称>/SKILL.md）',
      'editor.cat.rollout': '会话复盘（L2 · rollouts/）',
      'editor.cat.task_group': '主题汇总（L1 · MEMORY.md 子章节 · 只读）',
      'editor.scope': '跨端适用范围',
      'editor.scope.universal': '双端通用（默认）',
      'editor.scope.agyOnly': '仅 Antigravity 专属',
      'editor.scope.codexOnly': '仅 Codex 专属',
      'editor.scope.unknown': '未审核 / 待确认 (unknown)',
      'editor.scopeHintHtml': '<code>unknown</code> 保留检索可见但不自动升入 L0。',
      'editor.ws': '关联项目目录（可选）',
      'editor.wsPh': '/Users/you/workspace/my-project',
      'editor.wsHint': '归入对应项目 L1 章节并享受路径亲和度加权。',
      'editor.tags': '标签（逗号分隔，可选）',
      'editor.tagsPh': 'macOS, SQLite, 网络',
      'editor.body': '正文内容（Markdown）',
      'editor.bodyPh': '记录具体的背景、根因、验证过的命令或注意事项…',
      'editor.save': '保存修改',
      'editor.cancelNew': '取消新建',
      'editor.promote': '提炼为 Runbook',
      'editor.promoteTitle': '调用 Stage-2 将该高热复盘/排障记录提炼为标准 runbooks/SKILL.md',
      'editor.archive': '归档停用',
      'editor.delete': '永久删除',

      'rules.title': '核心规则 (L0)',
      'rules.sub': '采用「通用底座 + 客户端专属规则源」单一真源合成多端视图',
      'rules.helpBtn': '机制说明',
      'rules.rawModeBtn': '切换为批量文本模式',
      'rules.help1Html': '<strong>单一真源合成</strong>跨端通用底座 + 客户端专属规则源确定性编译生成 AGY 与 Codex 端视图，避免双边手动修改漂移。',
      'rules.help2Html': '<strong>分工维护原则</strong>共享红线放「跨端通用底座」；客户端私有配置分别放「AGY 专属规则源」与「Codex 专属规则源」。',
      'rules.help3Html': '<strong>安全受控块同步</strong>保存后仅更新已启用同步目标中的 <code>&lt;!-- BEGIN TRIMEMORY --&gt;</code> 受控块（写前自动备份至 <code>sync/backups/</code>）。',
      'rules.targetsLabel': '已启用同步目标：',
      'rules.viewDocBtn': '在分层树中检视完整 L0 原文 →',
      'rules.tab.shared': '跨端通用底座',
      'rules.tab.editable': '可编辑',
      'rules.tab.agyOnly': 'AGY 专属源',
      'rules.tab.codexOnly': 'Codex 专属源',
      'rules.tab.localReady': '本地预备',
      'rules.tab.agyPreview': 'AGY 合成预览',
      'rules.tab.codexPreview': 'Codex 合成预览',
      'rules.tab.readonly': '只读',
      'rules.docBadge': '可编辑规则源',
      'rules.tipsTitleHtml': '通用工程准则 <code>## General Tips</code>',
      'rules.tipsSub': '约束代码修改、测试执行、进程红线与部署核验准则',
      'rules.addTipPh': '输入新的顶层工程准则，回车添加…',
      'rules.addBtn': '添加',
      'rules.rawHint': '每行一条顶层准则；以 2 个空格开头的缩进行作为上一条准则的下级子项保存。',
      'rules.tipsRawPh': '每行一条工程准则…',
      'rules.prefsTitleHtml': '个人沟通与协作偏好 <code>## User preferences</code>',
      'rules.prefsSub': '约束回复语言、表达风格、操作习惯与环境偏好',
      'rules.addPrefPh': '输入新的顶层个人偏好，回车添加…',
      'rules.prefsRawPh': '每行一条个人偏好…',
      'rules.dirtyClean': '✓ 当前规则已保存并与磁盘一致',
      'rules.saveSubhint': '更新外部指令目标前自动备份至 sync/backups/，仅替换受控标记块内部内容。',
      'rules.saveBtn': '保存并同步目标',

      'privacy.title': '采集调度、健康巡检与隐私治理',
      'privacy.sub': '管理 macOS launchd 自动化周期、跨层引用完整性与会话级隐私排除',
      'ops.scanTitle': '1. 扫描闲置对话 → L2',
      'ops.scanDesc': '检查静默满阈值的对话并提炼为 L2 单篇档案。',
      'ops.scanBtn': '立即扫描',
      'ops.consTitle': '2. 归并 L2 变更 → L1/L0',
      'ops.consDesc': '立即将待归并的 L2 新记忆浓缩进 MEMORY.md 与 L0 总览。',
      'ops.consPreviewBtn': '预览 Diff',
      'ops.consPreviewTitle': '零写盘模拟归并、门禁预检并查看行级 Diff',
      'ops.consBtn': '立即归并',
      'ops.syncTitle': '3. 同步 L0 → 指令目标',
      'ops.syncDesc': '将最新 L0 摘要刷新至已配置的全局指令文件受控块。',
      'ops.syncBtn': '立即同步指令',
      'ops.reindexTitle': '4. 重建 SQLite 搜索索引',
      'ops.reindexDesc': '外部编辑器直接修改磁盘 Markdown 后重新同步 FTS5 索引。',
      'ops.reindexBtn': '重建搜索索引',

      'sched.title': '自动提取间隔、每日归并时刻与记忆语言',
      'sched.subHtml': '保存后写入 <code>config.json</code> 并热重载系统 <code>launchd</code> 调度任务',
      'sched.loading': '读取中…',
      'sched.stage1Title': 'Stage-1 · 日常对话扫描提取 (→ L2)',
      'sched.scanInterval': '后台巡检间隔',
      'sched.minUnit': '分钟 / 次 (5 ~ 1440)',
      'sched.idleThreshold': '对话静默触发阈值（防止对话中途截断）',
      'sched.minutes': '分钟',
      'sched.stage2Title': 'Stage-2 · 每日归并汇总 (L2 → L1 & L0)',
      'sched.tipHtml': '<strong>按需归并 (<code>--if-dirty</code>)：</strong>仅当存在新提取或修改的 L2 记录（或挂起的指令同步）时才执行归并；无变更时零模型开销跳过。',
      'sched.consTime': '每日自动归并时刻（24 小时制）',
      'sched.langLabel': '记忆提炼与归并语言 (Stage-1 / Stage-2)',
      'sched.langAuto': '自动（跟随会话语言）',
      'sched.langEn': 'English',
      'sched.langZh': '简体中文',
      'sched.saveBtn': '保存并更新调度',

      'audit.title': '记忆健康巡检与召回热度',
      'audit.sub': '零模型开销校验 L0→L1→L2 引用链、待挂载孤岛、超长章节与真实 CLI 召回频次',
      'audit.checking': '检测中…',
      'audit.unscoped': '含高置信无工作区孤岛',
      'audit.fixBtn': '一键修复断链与孤岛',
      'audit.purgePreviewBtn': '净化/裁剪预览',
      'audit.purgePreviewTitle': '预览噪声归档、陈旧会话清理与游离冷档案统计（零写盘）',
      'audit.evalSearchBtn': '检索自检',
      'audit.evalSearchTitle': '零模型只读运行 FTS5 混合检索 Recall@5 / MRR 自检',
      'audit.loading': '正在读取层级引用与召回统计…',

      'sessions.title': '宿主会话跟踪与隐私排除',
      'sessions.subHtml': '聊天附带 <code>#nomem</code> 或在下方手动排除后，立即清除未归并草稿并永久跳过；内部子代理自动过滤。',
      'sessions.tab.all': '全部',
      'sessions.tab.failed': '失败退避',
      'sessions.tab.ignored': '已排除',
      'sessions.tab.normal': '采集中',
      'sessions.tab.skipped': '自动跳过',

      'history.title': '归并变更历史与快照行级 Diff',
      'history.subHtml': '对比 <code>index/.backups/</code> 归并前快照与目标版本（只读审阅，L1 正文维持 Stage-2 守恒契约）',
      'history.close': '关闭 (Esc)',
      'history.baseline': '基线快照：',
      'history.loading': '正在读取归并快照…',
      'preview.title': '治理预览',
      'preview.sub': '零写盘模拟预览，确认无误后可一键执行落盘',
      'preview.apply': '确认应用',
      'preview.loading': '正在生成预览…',
    },
  };

  function getUiLang() {
    return currentLang;
  }

  function t(key) {
    const table = DICT[currentLang] || DICT.en;
    return (key in table) ? table[key] : (DICT.en[key] || key);
  }

  function L(zhText, enText) {
    return currentLang === 'zh' ? zhText : enText;
  }

  function applyI18nToDom() {
    if (typeof document === 'undefined') return;
    if (document.documentElement) {
      document.documentElement.lang = currentLang === 'zh' ? 'zh-CN' : 'en';
    }
    if (typeof document.title === 'string') {
      document.title = t('page.title');
    }
    if (typeof document.querySelectorAll !== 'function') return;
    document.querySelectorAll('[data-i18n]').forEach(el => {
      el.textContent = t(el.dataset.i18n);
    });
    document.querySelectorAll('[data-i18n-html]').forEach(el => {
      el.innerHTML = t(el.dataset.i18nHtml);
    });
    document.querySelectorAll('[data-i18n-placeholder]').forEach(el => {
      el.placeholder = t(el.dataset.i18nPlaceholder);
    });
    document.querySelectorAll('[data-i18n-title]').forEach(el => {
      el.title = t(el.dataset.i18nTitle);
    });
    document.querySelectorAll('[data-ui-lang]').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.uiLang === currentLang);
    });
  }

  function setUiLang(lang) {
    const next = normalizeLang(lang) || 'en';
    currentLang = next;
    try {
      if (typeof localStorage !== 'undefined') localStorage.setItem(STORAGE_KEY, next);
    } catch (e) {}
    applyI18nToDom();
    return currentLang;
  }

  root.__TRIMEMORY_I18N__ = {
    getUiLang,
    setUiLang,
    t,
    L,
    applyI18nToDom,
    DICT,
  };
  root.getUiLang = getUiLang;
  root.setUiLang = setUiLang;
  root.t = t;
  root.L = L;
  root.applyI18nToDom = applyI18nToDom;
})(typeof globalThis !== 'undefined' ? globalThis : window);

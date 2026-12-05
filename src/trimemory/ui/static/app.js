const HAS_DOM = typeof document !== 'undefined';
const $ = id => (HAS_DOM && typeof document.getElementById === 'function' ? document.getElementById(id) : null);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const _L = (zh, en) => (typeof globalThis !== 'undefined' && typeof globalThis.L === 'function' ? globalThis.L(zh, en) : en);
const _getLang = () => (typeof globalThis !== 'undefined' && typeof globalThis.getUiLang === 'function' ? globalThis.getUiLang() : 'en');

function catMeta(key) {
  const table = {
    note: { label: _L('随手笔记', 'Note'), dir: 'notes/', hint: _L('保存为 L2 notes/*.md 独立文档，适合补充零散事实、配置路径或备忘。', 'Saved as L2 notes/*.md for ad-hoc facts, config paths, or memos.') },
    preference: { label: _L('个人偏好', 'Preference'), dir: 'notes/', hint: _L('保存为 L2 notes/*.md，归并时会将长期偏好向上提炼进 L0 主文档。', 'Saved as L2 notes/*.md; long-term preferences are promoted to L0 during consolidation.') },
    tip: { label: _L('工程准则', 'Tip'), dir: 'notes/', hint: _L('保存为 L2 notes/*.md，归并时会将通用技术规范向上提炼进 L0 主文档。', 'Saved as L2 notes/*.md; cross-project invariants are promoted to L0 during consolidation.') },
    troubleshooting: { label: _L('排障经验', 'Troubleshooting'), dir: 'notes/', hint: _L('保存为 L2 notes/*.md，记录具体报错现象、根因定位与已验证修复方法。', 'Saved as L2 notes/*.md for verified root causes and fixes.') },
    runbook: { label: _L('运维手册', 'Runbook'), dir: 'runbooks/', hint: _L('保存为 L2 runbooks/<名称>/SKILL.md（保护同目录附属脚本），适合标准操作步骤。', 'Saved as L2 runbooks/<slug>/SKILL.md (preserves helper scripts in the same directory).') },
    rollout: { label: _L('会话复盘', 'Rollout'), dir: 'rollouts/', hint: _L('保存为 L2 rollouts/*.md，记录单次任务改动范围、验证结论与遗留事项。', 'Saved as L2 rollouts/*.md for distilled session findings and evidence.') },
    task_group: { label: _L('主题章节', 'Task Group'), dir: 'MEMORY.md', hint: _L('从属于 L1 主文档 MEMORY.md 的 # Task Group 子章节，由每日归并自动维护。', 'A # Task Group section inside L1 MEMORY.md maintained by Stage-2 consolidation.') },
  };
  return table[key] || { label: key, dir: '', hint: '' };
}

function agentLabel(key) {
  const table = {
    agy: 'Antigravity',
    codex: 'Codex',
    claude: 'Claude Code',
    claude_code: 'Claude Code',
    cursor: 'Cursor',
    windsurf: 'Windsurf',
    cline: 'Cline / Roo Code',
    opencode: 'OpenCode / Gemini CLI',
    chatgpt: 'ChatGPT',
    claude_web: _L('Claude 网页版', 'Claude Web'),
    gemini_app: 'Gemini App',
    markdown: _L('Markdown 导入', 'Markdown Import'),
    generic_text: _L('导出文本', 'Exported Text'),
    stage2: _L('Stage-2 归并', 'Stage-2 Consolidation'),
    manual: _L('手动创建', 'Manual'),
  };
  return table[key] || key;
}

function scopeMeta(key) {
  const table = {
    universal: { label: _L('双端通用', 'Universal'), cls: 'scope-universal' },
    agy_only: { label: _L('仅 AGY 专属', 'AGY Only'), cls: 'scope-agy' },
    codex_only: { label: _L('仅 Codex 专属', 'Codex Only'), cls: 'scope-codex' },
    unknown: { label: _L('未审核 (unknown)', 'Unreviewed (unknown)'), cls: 'scope-unknown' },
  };
  return table[key] || table.unknown;
}

function l0ViewMeta(key) {
  const table = {
    agy: {
      label: _L('Antigravity 视图', 'Antigravity View'),
      file: 'index/summary_agy.md',
      desc: _L(
        '由<strong>跨端通用底座 + AGY 专属规则源</strong>合成（<code>index/summary_agy.md</code>），不包含 Codex 专属规则源条目；同步至 Antigravity <code>AGENTS.md</code> 时，受控块在磁盘上写入精简三级召回指引与单行 <code>@[trimemory_agy](...)</code> 动态文件引用（宿主加载时展开全文，超出 23KB 展开预算时回退精简内联防硬截断）。',
        'Compiled from <strong>Shared Base + AGY Overlay</strong> (<code>index/summary_agy.md</code>), excluding Codex-only rules. Synced into Antigravity <code>AGENTS.md</code> via a compact recall header and <code>@[trimemory_agy](...)</code> dynamic include (auto-compacts inline if expanded size exceeds 23 KB).'
      ),
      ruleDesc: _L(
        '当前为<strong>只读完整合成预览</strong>（<code>index/summary_agy.md</code> = 跨端通用底座 + AGY 专属规则源）。要修改规则，请切换至「跨端通用底座」或「AGY 专属规则源」。',
        'Read-only <strong>compiled preview</strong> (<code>index/summary_agy.md</code> = Shared Base + AGY Overlay). Switch to Shared Base or AGY Overlay to edit rules.'
      ),
    },
    shared: {
      label: _L('跨端通用底座', 'Shared Base'),
      file: _L('index/summary_shared.md（同 memory_summary.md）', 'index/summary_shared.md (mirror: memory_summary.md)'),
      desc: _L(
        '跨端通用底座（物理文件 <code>index/summary_shared.md</code> 与 <code>index/memory_summary.md</code>）：保存双端共享的用户画像、跨项目准则与项目路由表。',
        'Shared L0 base (<code>index/summary_shared.md</code> and mirror <code>index/memory_summary.md</code>): stores cross-agent user profile, invariants, and project routing.'
      ),
      ruleDesc: _L(
        '当前正在编辑<strong>跨端通用底座</strong>（推荐默认）：保存后会自动重编译 Antigravity 与 Codex 两份完整视图，同时保留各端专属规则源中的条目。',
        'Editing the <strong>Shared Base</strong> (recommended default): saving deterministically recompiles both Antigravity and Codex views while preserving client overlays.'
      ),
    },
    codex: {
      label: _L('Codex 视图', 'Codex View'),
      file: 'index/summary_codex.md',
      desc: _L(
        '由<strong>跨端通用底座 + Codex 专属规则源</strong>合成（<code>index/summary_codex.md</code>）；启用 Codex 同步后会写入 <code>~/.codex/AGENTS.md</code>（否则仅保存在本地记忆目录）。',
        'Compiled from <strong>Shared Base + Codex Overlay</strong> (<code>index/summary_codex.md</code>); synced to <code>~/.codex/AGENTS.md</code> when enabled.'
      ),
      ruleDesc: _L(
        '当前为<strong>只读完整合成视图</strong>（<code>index/summary_codex.md</code> = 跨端通用底座 + Codex 专属规则源）。要修改规则，请切换至「跨端通用底座」或「Codex 专属规则源」。',
        'Read-only <strong>compiled view</strong> (<code>index/summary_codex.md</code> = Shared Base + Codex Overlay). Switch to Shared Base or Codex Overlay to edit rules.'
      ),
    },
    agy_only: {
      label: _L('AGY 专属规则源', 'AGY Overlay'),
      file: 'index/agy_only_rules.json → summary_agy.md',
      desc: _L('仅对 Antigravity 生效的专属规则源。', 'Rules applied exclusively to Antigravity.'),
      ruleDesc: _L(
        '当前正在编辑 <strong>AGY 专属规则源</strong>（<code>index/agy_only_rules.json</code>）：保存后会自动与通用底座合并生成 <code>index/summary_agy.md</code>，不会混入通用底座或 Codex 视图。',
        'Editing the <strong>AGY Overlay</strong> (<code>index/agy_only_rules.json</code>): compiled with Shared Base into <code>index/summary_agy.md</code> without affecting Codex.'
      ),
    },
    codex_only: {
      label: _L('Codex 专属规则源', 'Codex Overlay'),
      file: 'index/codex_only_rules.json → summary_codex.md',
      desc: _L('仅对 Codex 生效的专属规则源。', 'Rules applied exclusively to Codex.'),
      ruleDesc: _L(
        '当前正在编辑 <strong>Codex 专属规则源</strong>（<code>index/codex_only_rules.json</code>）：保存后会自动与通用底座合并生成 <code>index/summary_codex.md</code>；若配置已启用 Codex 目标同步，还会同步到 <code>~/.codex/AGENTS.md</code>。',
        'Editing the <strong>Codex Overlay</strong> (<code>index/codex_only_rules.json</code>): compiled with Shared Base into <code>index/summary_codex.md</code> and synced to <code>~/.codex/AGENTS.md</code> when enabled.'
      ),
    },
  };
  return table[key] || table.shared;
}

function reasonLabel(key) {
  const table = {
    nomem_marker: _L('消息含 #nomem 隐私标记', 'Contains #nomem privacy marker'),
    marker: _L('消息含 #nomem 隐私标记', 'Contains #nomem privacy marker'),
    ui: _L('在管理页手动排除', 'Excluded manually via Web UI'),
    cli: _L('通过命令行手动排除', 'Excluded manually via CLI'),
    manual: _L('手动排除采集', 'Excluded manually'),
    opt_out: _L('历史隐私排除', 'Legacy privacy opt-out'),
    ignored: _L('已排除采集', 'Excluded from ingestion'),
    agy_subagent: _L('Antigravity 内部子代理（自动跳过）', 'Antigravity internal subagent (auto-skipped)'),
    agy_headless_exec: _L('Antigravity 无头调用（自动跳过）', 'Antigravity headless call (auto-skipped)'),
    codex_subagent: _L('Codex 内部子代理（自动跳过）', 'Codex internal subagent (auto-skipped)'),
    codex_headless_exec: _L('跨端委派子任务（自动跳过）', 'Delegated subagent run (auto-skipped)'),
    codex_delegated: _L('Codex 委派子任务（自动跳过）', 'Codex delegated subagent (auto-skipped)'),
    codex_automation: _L('Codex 自动化任务（自动跳过）', 'Codex automation task (auto-skipped)'),
    internal_recursive: _L('内部递归调用（自动跳过）', 'Internal recursive call (auto-skipped)'),
    skipped: _L('无新增长期记忆（已跳过）', 'No new long-term memory (skipped)'),
    skipped_not_retained: _L('无留存价值跳过（模型判定无需提炼）', 'Not retained (filtered by Stage-1 gate)'),
    written: _L('已提炼写入 L2', 'Extracted to L2'),
    noop_gate: _L('轻量问答（无需提炼）', 'Light Q&A (skipped)'),
    noop_empty: _L('无有效对话内容', 'No extractable turns'),
    deferred: _L('等待下次扫描重试', 'Deferred for next scan'),
    failed: _L('扫描提取失败（退避等待重试）', 'Scan failed (in retry backoff)'),
  };
  return table[key] || key;
}

let treeData = null;
let activeTier = 'l0'; // Exclusive tier view: 'l0' | 'l1' | 'l2'
let activeL0View = null; // 'agy' | 'shared' | 'codex'
let activeRuleView = 'shared'; // 'shared' | 'agy_only' | 'codex_only' | 'agy' | 'codex'
let rulesDirty = false;
let currentRulesPayload = { readonly: false, tips: [], preferences: [], shared_tips: [], shared_preferences: [], specific_tips: [], specific_preferences: [] };
let rulesLoadedOnce = false;
let selectedTreeKey = 'l0:doc';
let collapsedNodes = { 'l2:archive': true };
let current = null, lastSelectedId = null, isCreatingNew = false, records = [], allSessions = [], sessionFilter = 'all';
let coldOnlyFilter = false, activeGroupTitles = [];
let historyPayload = null, activeHistoryTier = 'l1', historyLoadSeq = 0;
let ruleRawMode = false, mdRenderMode = true, lastRawDocText = '', toastTimer = null;

const SVG = {
  doc: '<svg class="ico ico-sm" viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>',
  folder: '<svg class="ico ico-sm" viewBox="0 0 24 24"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>',
  sec: '<svg class="ico ico-sm" viewBox="0 0 24 24"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></svg>',
  link: '<svg class="ico ico-sm" viewBox="0 0 24 24"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg>',
  code: '<svg class="ico ico-sm" viewBox="0 0 24 24"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg>',
  archive: '<svg class="ico ico-sm" viewBox="0 0 24 24"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>',
};

function renderInlineMd(s) {
  let out = esc(s);
  out = out.replace(/`([^`]+)`/g, '<code>$1</code>');
  out = out.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  return out;
}

function renderMarkdownHtml(rawText, rendered = true) {
  const text = String(rawText || '');
  if (!rendered) {
    return `<div class="doc-viewer">${esc(text)}</div>`;
  }
  const lines = text.split('\n');
  const html = [];
  let inCode = false, codeBuf = [], inList = false;
  const closeList = () => { if (inList) { html.push('</ul>'); inList = false; } };
  for (const line of lines) {
    if (line.trim().startsWith('```')) {
      closeList();
      if (inCode) {
        html.push(`<pre><code>${esc(codeBuf.join('\n'))}</code></pre>`);
        codeBuf = [];
        inCode = false;
      } else {
        inCode = true;
      }
      continue;
    }
    if (inCode) { codeBuf.push(line); continue; }
    const hMatch = line.match(/^(#{1,3})\s+(.*)$/);
    if (hMatch) {
      closeList();
      const lvl = hMatch[1].length;
      html.push(`<h${lvl}>${renderInlineMd(hMatch[2])}</h${lvl}>`);
      continue;
    }
    const liMatch = line.match(/^(\s*)[-*+]\s+(.*)$/);
    if (liMatch) {
      if (!inList) { html.push('<ul>'); inList = true; }
      const indent = Math.min(3, Math.floor(liMatch[1].length / 2));
      const style = indent ? ` style="margin-left:${indent * 14}px"` : '';
      html.push(`<li${style}>${renderInlineMd(liMatch[2])}</li>`);
      continue;
    }
    if (!line.trim()) {
      closeList();
      continue;
    }
    closeList();
    html.push(`<p>${renderInlineMd(line)}</p>`);
  }
  closeList();
  if (inCode && codeBuf.length) html.push(`<pre><code>${esc(codeBuf.join('\n'))}</code></pre>`);
  return `<div class="doc-viewer md-rendered">${html.join('')}</div>`;
}

function renderDocViewerHtml(rawText) {
  lastRawDocText = String(rawText || '');
  return renderMarkdownHtml(lastRawDocText, mdRenderMode);
}

if ($('toggle-md-mode')) {
  $('toggle-md-mode').onclick = () => {
    mdRenderMode = !mdRenderMode;
    $('toggle-md-mode').textContent = mdRenderMode ? _L('源码', 'Source') : _L('排版', 'Rendered');
    renderInspector();
  };
}
if ($('copy-doc-btn')) {
  $('copy-doc-btn').onclick = async () => {
    try {
      await navigator.clipboard.writeText(lastRawDocText || '');
      message(_L('已复制当前文档内容到剪贴板', 'Copied document text to clipboard'));
    } catch (e) { message(_L('复制失败', 'Copy failed')); }
  };
}

function normRuleKey(s) {
  return String(s || '').trim().replace(/^[-*+]\s+/, '').replace(/\s+/g, ' ').toLowerCase();
}
function renderScopeBadge(app, category = '') {
  if (category === 'task_group' && (!app || app === 'unknown' || app === 'universal')) {
    return `<span class="badge scope-universal">${esc(_L('共享章节', 'Shared Group'))}</span>`;
  }
  const m = scopeMeta(app);
  return `<span class="badge ${m.cls}">${esc(m.label)}</span>`;
}
function formatSyncFeedback(syncedTargets, prefixLabel = '') {
  const list = Array.isArray(syncedTargets) ? syncedTargets : [];
  const head = prefixLabel ? `${prefixLabel}${_L('；', '; ')}` : '';
  if (!list.length) {
    return prefixLabel
      ? `${prefixLabel}${_L('（当前未配置外部同步目标，仅更新本地文件）', ' (no external sync targets configured; local files updated)')}`
      : _L('当前未配置外部同步目标', 'No external sync targets configured');
  }
  const failed = list.filter(x => x.status === 'error' || x.status === 'invalid_markers');
  const skipped = list.filter(x => x.status && x.status.startsWith('skipped_'));
  const updated = list.filter(x => x.status === 'updated').length;
  const unchanged = list.filter(x => x.status === 'unchanged').length;
  if (failed.length) {
    const detail = failed.map(x => `${x.target} (${x.status}${x.error ? ': ' + x.error : ''})`).join('; ');
    return `${head}${_L('同步异常：', 'Sync error: ')}${detail}`;
  }
  const parts = [];
  if (updated) parts.push(_L(`已更新 ${updated} 个目标`, `updated ${updated} target(s)`));
  if (unchanged) parts.push(_L(`${unchanged} 个目标无变化`, `${unchanged} unchanged`));
  if (skipped.length) parts.push(_L(`跳过缺失目录 ${skipped.length} 个`, `skipped ${skipped.length} missing dir(s)`));
  return head + (parts.join(_L('，', ', ')) || _L(`已检查 ${list.length} 个目标`, `checked ${list.length} target(s)`));
}
function currentL0Obj() {
  if (!treeData) return null;
  const views = treeData.l0_views || {};
  const v = activeL0View || treeData.default_l0_view || 'shared';
  return views[v] || treeData.l0;
}

async function api(path, method = 'GET', data) {
  const opts = { method, headers: {} };
  if (data !== undefined) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(data);
  }
  const r = await fetch('/api/' + path, opts);
  const x = await r.json();
  if (!r.ok) throw Error(x.error || _L('请求失败', 'Request failed'));
  return x;
}

function message(s) {
  const el = $('toast');
  if (!el) return;
  el.textContent = s;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 3500);
}
function report(err) { message(err.message || String(err)); }

function fmtDate(ts) {
  if (!ts) return '';
  const d = typeof ts === 'string' && !/^\d+(\.\d+)?$/.test(ts) ? new Date(ts) : new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return '';
  const pad = n => String(n).padStart(2, '0');
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function fmtBytesKb(bytes) {
  const n = Number(bytes) || 0;
  return `${(n / 1000).toFixed(1)} KB`;
}

function buildSyncBudgetsHtml(info) {
  const budgets = (info && Array.isArray(info.sync_budgets)) ? info.sync_budgets : [];
  const pending = Boolean(info && info.instruction_sync_pending);
  const failures = (info && Array.isArray(info.instruction_sync_failures)) ? info.instruction_sync_failures : [];
  if (!budgets.length && !pending) return '';

  const pendingHtml = pending ? `<div class="sync-pending-alert">
    <div>
      <strong>● ${esc(_L('存在挂起的全局指令同步重试', 'Pending host instruction sync retry'))}</strong>
      ${failures.length ? `<span> · ${esc(failures.map(f => `${(f.target || '').split('/').slice(-2).join('/')}: ${f.status || f.error || 'failed'}`).join('; '))}</span>` : `<span> · ${esc(_L('下次归并或点击右侧按钮将零模型重试同步', 'Will retry automatically with zero LLM calls on next consolidation or click retry'))}</span>`}
    </div>
    <button class="btn sm" data-retry-sync="1" type="button">${esc(_L('立即重试同步', 'Retry Sync Now'))}</button>
  </div>` : '';

  const cardsHtml = budgets.length ? `<div class="budget-grid">
    ${budgets.map(b => {
      const maxB = Number(b.max_bytes) || 23000;
      const expB = Number(b.expanded_bytes ?? b.bytes) || 0;
      const ratio = Number(b.usage_ratio ?? (maxB > 0 ? expB / maxB : 0));
      const pct = Math.min(100, Math.max(0, ratio * 100));
      const tierCls = (ratio >= 0.95 || b.status === 'error') ? 'crit' : (ratio >= 0.80 ? 'warn' : '');
      const vLabel = l0ViewMeta(b.view).label || b.view || 'L0';
      const shortPath = String(b.target || '').split('/').slice(-2).join('/') || b.target || '';
      const modePill = b.status === 'error'
        ? `<span class="badge" style="color:var(--danger);border-color:var(--danger-border)">${esc(_L('超出上限', 'Over Limit'))}</span>`
        : (b.compacted
            ? `<span class="badge cat-troubleshooting">${esc(_L('已回退精简内联', 'Compacted Inline'))}</span>`
            : (ratio >= 0.80
                ? `<span class="badge cat-troubleshooting">${esc(_L('容量预警', 'Near Cap'))}</span>`
                : `<span class="badge scope-universal">${esc(_L('预算健康', 'Healthy'))}</span>`));
      return `<div class="budget-card ${tierCls}">
        <div class="budget-top">
          <span class="budget-title">
            <span class="truncate">${esc(vLabel)} · <code>${esc(shortPath)}</code></span>
            ${modePill}
          </span>
          <span class="budget-num">${esc(fmtBytesKb(expB))} / ${esc(fmtBytesKb(maxB))} (${pct.toFixed(1)}%)</span>
        </div>
        <div class="budget-track"><div class="budget-fill ${tierCls}" style="width:${pct.toFixed(1)}%"></div></div>
      </div>`;
    }).join('')}
  </div>` : '';

  return pendingHtml + cardsHtml;
}

function renderSyncBudgetStrip(containerId, info) {
  const el = $(containerId);
  if (!el) return;
  const html = buildSyncBudgetsHtml(info);
  el.hidden = !html;
  el.innerHTML = html;
  if (html && typeof el.querySelectorAll === 'function') {
    el.querySelectorAll('[data-retry-sync]').forEach(btn => {
      btn.onclick = () => runAction('sync-instructions');
    });
  }
}

function renderLastRunsStrip(lastRuns) {
  const el = $('last-runs-strip');
  if (!el) return;
  const scanList = (lastRuns && Array.isArray(lastRuns.scan)) ? lastRuns.scan : [];
  const consList = (lastRuns && Array.isArray(lastRuns.consolidate)) ? lastRuns.consolidate : [];
  if (!scanList.length && !consList.length) {
    el.hidden = true;
    el.innerHTML = '';
    return;
  }

  const fmtRunBox = (label, item, kind) => {
    if (!item) {
      return `<div class="run-summary-box">
        <div class="run-summary-left"><strong>${esc(label)}</strong><span class="subtle">${esc(_L('暂无近期运行记录', 'No recent runs'))}</span></div>
      </div>`;
    }
    const status = String(item.status || 'ok');
    const isErr = status === 'error' || Boolean(item.error);
    const isWarn = !isErr && status === 'partial_failure';
    const pillCls = isErr ? 'status-error' : (isWarn ? 'status-pending' : 'status-active');
    const pillTxt = isErr ? _L('异常', 'Error') : (isWarn ? _L('部分失败', 'Partial') : (status === 'skipped_clean' ? _L('无脏跳过', 'Clean Skip') : _L('正常', 'OK')));
    const ts = fmtDate(item.timestamp || item.finished_at || item.started_at || item.updated_at);
    const durMs = Number(item.duration_ms ?? item.elapsed_ms ?? 0);
    const durTxt = durMs > 0 ? (durMs >= 1000 ? `${(durMs / 1000).toFixed(1)}s` : `${Math.round(durMs)}ms`) : '';
    let detail = '';
    if (isErr) {
      detail = item.error_type ? `${item.error_type}` : _L('执行中止', 'Aborted');
    } else if (kind === 'scan') {
      detail = _L(
        `写入 ${item.written ?? 0} · 跳过 ${item.skipped ?? 0}${item.failed ? ` · 失败 ${item.failed}` : ''}`,
        `written ${item.written ?? 0} · skipped ${item.skipped ?? 0}${item.failed ? ` · failed ${item.failed}` : ''}`
      );
    } else {
      detail = item.processed_count !== undefined
        ? _L(`归并 ${item.processed_count} 条`, `consolidated ${item.processed_count}`)
        : (status === 'skipped_clean' ? _L('零模型开销跳过', 'Skipped cleanly (0 LLM calls)') : status);
    }
    const errDetailHtml = (isErr && item.error)
      ? `<div class="run-error-detail">${esc(item.error)}</div>`
      : '';
    return `<div class="run-summary-box${isErr ? ' run-error' : ''}">
      <div style="width:100%">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
          <div class="run-summary-left">
            <strong>${esc(label)}</strong>
            <span class="status-pill ${pillCls}">${esc(pillTxt)}</span>
            <span class="subtle">${esc(detail)}</span>
          </div>
          <span class="subtle" style="font-family:var(--mono)">${esc([ts, durTxt].filter(Boolean).join(' · '))}</span>
        </div>
        ${errDetailHtml}
      </div>
    </div>`;
  };

  el.hidden = false;
  el.innerHTML = fmtRunBox(_L('最近扫描 (scan)', 'Last Scan'), scanList[0], 'scan') + fmtRunBox(_L('最近归并 (consolidate)', 'Last Consolidation'), consList[0], 'consolidate');
}

function telemetrySchemaLabel(name) {
  const table = {
    stage1_extraction: _L('Stage-1 提取', 'Stage-1 Extract'),
    memory_consolidation: _L('Stage-2 归并', 'Stage-2 Consolidate'),
    active_remember: _L('主动记忆', 'Remember'),
    runbook_promotion: _L('Runbook 晋升', 'Promote Runbook'),
  };
  return table[name] || name;
}

function fmtMs(ms) {
  const n = Number(ms) || 0;
  if (n <= 0) return '0ms';
  return n >= 1000 ? `${(n / 1000).toFixed(1)}s` : `${Math.round(n)}ms`;
}

function renderTelemetryStrip(tel) {
  const el = $('telemetry-strip');
  if (!el) return;
  if (!tel || typeof tel !== 'object') {
    el.hidden = true;
    el.innerHTML = '';
    return;
  }
  const total = Number(tel.total_calls || 0);
  el.hidden = false;
  if (!total) {
    el.innerHTML = `<div class="telemetry-head">
      <strong>${esc(_L('模型调用遥测 (provider_telemetry.jsonl)', 'Provider Telemetry (provider_telemetry.jsonl)'))}</strong>
      <span class="subtle">${esc(_L('暂无近期调用记录；下次扫描、归并或主动记忆后自动汇总耗时与 Token 指标', 'No recent LLM calls; latency and token metrics will appear after the next run'))}</span>
    </div>`;
    return;
  }
  const okRate = (((Number(tel.ok_calls || 0)) / total) * 100).toFixed(1);
  const tokIn = Number(tel.total_input_tokens || 0);
  const tokOut = Number(tel.total_output_tokens || 0);
  const tokText = (tokIn || tokOut)
    ? `<span>Tokens: <strong>${esc(tokIn.toLocaleString())}</strong> in / <strong>${esc(tokOut.toLocaleString())}</strong> out</span>`
    : `<span>${esc(_L('输入字符：', 'Prompt chars: '))}<strong>${esc(Number(tel.total_prompt_chars || 0).toLocaleString())}</strong></span>`;
  const bySchema = tel.by_schema && typeof tel.by_schema === 'object' ? Object.entries(tel.by_schema) : [];
  const schemaBadges = bySchema.map(([name, info]) => {
    const label = telemetrySchemaLabel(name);
    const errPart = info.errors ? _L(` · 错 ${info.errors}`, ` · err ${info.errors}`) : '';
    return `<span class="badge">${esc(label)}: ${esc(info.calls)} / P95 ${esc(fmtMs(info.p95_ms))}${esc(errPart)}</span>`;
  }).join('');
  el.innerHTML = `<div class="telemetry-head">
    <strong>${esc(_L(`模型调用遥测（近 ${total} 次）`, `Provider Telemetry (${total} calls)`))}</strong>
    <div class="telemetry-metrics">
      <span>${esc(_L('成功率：', 'Success: '))}<strong>${esc(okRate)}%</strong>${tel.error_calls ? _L(` (错 ${tel.error_calls})`, ` (${tel.error_calls} err)`) : ''}</span>
      <span>P50: <strong>${esc(fmtMs(tel.p50_ms))}</strong></span>
      <span>P95: <strong>${esc(fmtMs(tel.p95_ms))}</strong></span>
      ${tokText}
    </div>
  </div>
  ${schemaBadges ? `<div class="telemetry-schemas">${schemaBadges}</div>` : ''}`;
}

function buildNearDupHtml(pairs) {
  const list = Array.isArray(pairs) ? pairs : [];
  if (!list.length) return '';
  return list.slice(0, 6).map((p, idx) => {
    const pct = Math.round((Number(p.ratio) || 0) * 100);
    const secLabel = p.section === 'preferences' ? 'User preferences' : 'General Tips';
    const viewLabel = l0ViewMeta(p.view).label || p.view || 'L0';
    const recA = p.recommended_keep === 'a';
    return `<div class="near-dup-card" data-nd-idx="${idx}">
      <div class="near-dup-head">
        <span>⚠ ${esc(_L(`发现 L0 近似重复规则（${viewLabel} · ${secLabel} · 重合度 ${pct}%）`, `Near-duplicate L0 rules (${viewLabel} · ${secLabel} · ${pct}% overlap)`))}</span>
        <span class="subtle" style="color:var(--amber-ink)">${esc(_L('保留表述更清晰的一条并移除冗余副本（零模型、立即同步）', 'Keep the clearer wording and remove the duplicate (zero LLM, syncs immediately)'))}</span>
      </div>
      <div class="near-dup-cols">
        <div class="near-dup-opt">
          <div class="near-dup-text">${esc(p.rule_a)}</div>
          <div style="display:flex;align-items:center;justify-content:space-between;gap:6px">
            <span class="subtle">${recA ? _L('推荐保留 · ', 'Recommended · ') : ''}${p.a_in_shared ? _L('来自共享底座', 'From Shared Base') : _L('来自端专属源', 'From Client Overlay')}</span>
            <button class="btn sm${recA ? ' primary' : ''}" type="button" data-nd-keep="a" data-nd-idx="${idx}">${esc(_L('保留此条、删另一条', 'Keep This'))}</button>
          </div>
        </div>
        <div class="near-dup-opt">
          <div class="near-dup-text">${esc(p.rule_b)}</div>
          <div style="display:flex;align-items:center;justify-content:space-between;gap:6px">
            <span class="subtle">${!recA ? _L('推荐保留 · ', 'Recommended · ') : ''}${p.b_in_shared ? _L('来自共享底座', 'From Shared Base') : _L('来自端专属源', 'From Client Overlay')}</span>
            <button class="btn sm${!recA ? ' primary' : ''}" type="button" data-nd-keep="b" data-nd-idx="${idx}">${esc(_L('保留此条、删另一条', 'Keep This'))}</button>
          </div>
        </div>
      </div>
    </div>`;
  }).join('');
}

function bindNearDupHandlers(container, pairs) {
  if (!container || typeof container.querySelectorAll !== 'function') return;
  container.querySelectorAll('[data-nd-keep]').forEach(btn => {
    btn.onclick = async () => {
      const idx = Number(btn.dataset.ndIdx);
      const keepSide = btn.dataset.ndKeep;
      const item = pairs[idx];
      if (!item) return;
      const keepRule = keepSide === 'a' ? item.rule_a : item.rule_b;
      const removeRule = keepSide === 'a' ? item.rule_b : item.rule_a;
      btn.disabled = true;
      try {
        const res = await api('rules/dedupe', 'POST', {
          view: item.edit_view || item.view || 'shared',
          section: item.section,
          keep_rule: keepRule,
          remove_rule: removeRule,
          sync: true,
        });
        message(formatSyncFeedback(res.synced_targets, _L('已移除重复 L0 规则', 'Removed duplicate L0 rule')));
        if ($('rules') && !$('rules').hidden) await loadRules();
        if ($('privacy') && !$('privacy').hidden) await loadPrivacy({ skipActionSync: true });
        await refreshSidebarCounts({ skipActionSync: true });
      } catch (e) {
        btn.disabled = false;
        report(e);
      }
    };
  });
}

function renderDiffViewerHtml(diffText) {
  const raw = String(diffText || '').trim();
  if (!raw) {
    return `<div class="empty">${esc(_L('该快照与对比版本内容一致（无行级差异）', 'No line-level differences between snapshot and target'))}</div>`;
  }
  return raw.split('\n').map(line => {
    let cls = '';
    if (line.startsWith('@@')) cls = 'diff-hunk';
    else if (line.startsWith('+++') || line.startsWith('---')) cls = 'diff-meta';
    else if (line.startsWith('+')) cls = 'diff-add';
    else if (line.startsWith('-')) cls = 'diff-del';
    return `<div class="diff-line ${cls}">${esc(line)}</div>`;
  }).join('');
}

function renderHistoryDrawerBody() {
  if (!historyPayload) return;
  const cons = historyPayload.consolidation || {};
  const cBox = $('history-changelog-box');
  if (cBox) {
    if (cons.changelog) {
      const pCount = Array.isArray(cons.processed_ids) ? cons.processed_ids.length : 0;
      const tStr = fmtDate(cons.updated_at);
      cBox.hidden = false;
      cBox.innerHTML = `<div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:3px">
        <strong>${esc(_L(`最近一次自动归并摘要${pCount ? `（处理 ${pCount} 条记录）` : ''}`, `Last Consolidation Summary${pCount ? ` (${pCount} records)` : ''}`))}</strong>
        ${tStr ? `<span class="subtle" style="font-family:var(--mono)">${esc(tStr)}</span>` : ''}
      </div>
      <div style="white-space:pre-wrap;color:var(--ink-secondary)">${esc(cons.changelog)}</div>`;
    } else {
      cBox.hidden = true;
      cBox.innerHTML = '';
    }
  }

  const sel = $('history-stamp-select');
  const snaps = Array.isArray(historyPayload.snapshots) ? historyPayload.snapshots : [];
  if (sel) {
    if (!snaps.length) {
      sel.innerHTML = `<option value="">${esc(_L('暂无 index/.backups/ 历史快照', 'No snapshots in index/.backups/ yet'))}</option>`;
      sel.disabled = true;
    } else {
      sel.disabled = false;
      const curStamp = historyPayload.selected_stamp || snaps[0].stamp;
      sel.innerHTML = snaps.map((s, idx) => {
        const dt = fmtDate(s.timestamp) || s.stamp;
        const suffix = idx === 0 ? _L(' · 最新归并前基线 → 当前', ' · Latest baseline → current') : _L(' · 历史相邻快照对比', ' · Adjacent snapshot diff');
        return `<option value="${esc(s.stamp)}"${s.stamp === curStamp ? ' selected' : ''}>${esc(dt)} (${esc(String(s.stamp).slice(-8))})${suffix}</option>`;
      }).join('');
    }
  }

  if ($('history-tier-l1')) $('history-tier-l1').classList.toggle('active', activeHistoryTier === 'l1');
  if ($('history-tier-l0')) $('history-tier-l0').classList.toggle('active', activeHistoryTier === 'l0');

  const diffText = activeHistoryTier === 'l0' ? (historyPayload.l0_diff || '') : (historyPayload.l1_diff || '');
  const stats = activeHistoryTier === 'l0' ? (historyPayload.l0_stats || {}) : (historyPayload.l1_stats || {});
  if ($('history-diff-stats')) {
    const addN = Number(stats.added || 0);
    const delN = Number(stats.removed || 0);
    $('history-diff-stats').innerHTML = (addN || delN)
      ? `<span class="badge" style="color:var(--emerald-ink);border-color:var(--emerald-border)">+${esc(addN)}</span> <span class="badge" style="color:var(--danger);border-color:var(--danger-border)">-${esc(delN)}</span>`
      : `<span class="subtle">${esc(_L('0 行变更', '0 lines changed'))}</span>`;
  }
  if ($('history-diff-body')) {
    $('history-diff-body').innerHTML = snaps.length
      ? renderDiffViewerHtml(diffText)
      : `<div class="empty">${esc(_L('当前尚无归并前快照（首次执行 Stage-2 归并后自动在 index/.backups/ 生成时间线）', 'No pre-consolidation snapshots yet (created automatically in index/.backups/ on Stage-2 runs)'))}</div>`;
  }
}

async function openHistoryDrawer(defaultTier = 'l1', stamp = '') {
  if (defaultTier === 'l0' || defaultTier === 'l1') activeHistoryTier = defaultTier;
  if ($('history-backdrop')) $('history-backdrop').hidden = false;
  if ($('history-drawer')) $('history-drawer').hidden = false;
  if ($('history-diff-body') && !historyPayload) {
    $('history-diff-body').innerHTML = `<div class="empty">${esc(_L('正在读取归并快照与计算行级 Diff…', 'Loading consolidation snapshots and computing diff…'))}</div>`;
  }
  const seq = ++historyLoadSeq;
  try {
    const q = stamp ? `?stamp=${encodeURIComponent(stamp)}` : '';
    const res = await api('history' + q);
    if (seq !== historyLoadSeq) return;
    historyPayload = res;
    renderHistoryDrawerBody();
  } catch (e) {
    if (seq === historyLoadSeq) report(e);
  }
}

function closeHistoryDrawer() {
  if ($('history-backdrop')) $('history-backdrop').hidden = true;
  if ($('history-drawer')) $('history-drawer').hidden = true;
}

// ==================== Governance Preview Drawer (Consolidate / Compact / Promote) ====================
let previewState = null; // { kind, payload, tier, onApply }
let previewLoadSeq = 0;

function closePreviewDrawer() {
  previewLoadSeq++;
  if ($('preview-backdrop')) $('preview-backdrop').hidden = true;
  if ($('preview-drawer')) $('preview-drawer').hidden = true;
  previewState = null;
}

function renderPreviewDrawerBody() {
  if (!previewState) return;
  const { kind, payload, tier } = previewState;
  const metaBox = $('preview-meta-box');
  const toolbar = $('preview-toolbar');
  const bodyEl = $('preview-body');
  const applyBtn = $('preview-apply-btn');

  if (kind === 'promote-runbook') {
    if (toolbar) toolbar.hidden = true;
    if (metaBox) {
      metaBox.hidden = false;
      const srcCount = Array.isArray(payload.source_records) ? payload.source_records.length : 0;
      metaBox.innerHTML = `<div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:4px">
        <strong>${esc(_L('拟写入：', 'Target file: '))}<code>${esc(payload.target_file || '')}</code></strong>
        <span class="badge cat-runbook">${esc(payload.applicability || 'universal')}</span>
      </div>
      <div style="color:var(--ink-secondary)">${esc(_L('标题：', 'Title: '))}<strong>${esc(payload.title || '')}</strong> · ${esc(_L(`来源记录 ${srcCount} 篇`, `${srcCount} source record(s)`))}</div>
      ${payload.summary ? `<div class="subtle" style="margin-top:3px">${esc(_L('摘要：', 'Summary: '))}${esc(payload.summary)}</div>` : ''}`;
    }
    if (bodyEl) {
      bodyEl.innerHTML = `<div class="preview-md-body">${esc(payload.runbook_markdown || '')}</div>`;
    }
    if (applyBtn) {
      applyBtn.hidden = false;
      applyBtn.disabled = false;
      applyBtn.textContent = _L('确认写入 Runbook', 'Write Runbook');
    }
    return;
  }

  const changed = Array.isArray(payload.changed_groups) ? payload.changed_groups : [];
  if (metaBox) {
    metaBox.hidden = false;
    const chgPills = changed.map(c => `<span class="badge">${esc(c.action)}: ${esc(c.title)}</span>`).join(' ');
    metaBox.innerHTML = `<div style="margin-bottom:4px"><strong>${esc(payload.changelog || _L('预览完成（门禁全部通过，尚未写入磁盘）', 'Preview ready (all safety gates passed, no disk writes)'))}</strong></div>
      ${chgPills ? `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:4px">${chgPills}</div>` : `<div class="subtle">${esc(_L('无 L1 章节变更', 'No L1 group changes'))}</div>`}`;
  }
  if (toolbar) {
    toolbar.hidden = false;
    if ($('preview-toolbar-left')) {
      const processed = payload.processed_count ?? 0;
      const budgets = Array.isArray(payload.synced_targets)
        ? payload.synced_targets.map(t => `${(t.target || '').split('/').slice(-2).join('/')}: ${fmtBytesKb(t.expanded_bytes ?? t.bytes)}`).join(' · ')
        : '';
      $('preview-toolbar-left').innerHTML = `<span class="subtle">${esc(_L(`待处理 ${processed} 条${budgets ? ` · 预计展开：${budgets}` : ''}`, `${processed} record(s)${budgets ? ` · Projected: ${budgets}` : ''}`))}</span>`;
    }
  }
  if ($('preview-tier-l1')) $('preview-tier-l1').classList.toggle('active', tier === 'l1');
  if ($('preview-tier-l0')) $('preview-tier-l0').classList.toggle('active', tier === 'l0');
  const diffText = tier === 'l0' ? (payload.l0_diff || '') : (payload.l1_diff || '');
  if (bodyEl) bodyEl.innerHTML = renderDiffViewerHtml(diffText);
  if (applyBtn) {
    const hasDiff = Boolean((payload.l1_diff || '').trim() || (payload.l0_diff || '').trim() || (payload.processed_count || 0) > 0);
    applyBtn.hidden = !hasDiff;
    applyBtn.disabled = false;
    applyBtn.textContent = kind === 'compact-group' ? _L('确认应用压缩/拆分', 'Apply Compaction / Split') : _L('确认正式归并', 'Apply Consolidation');
  }
}

async function openPreviewDrawer({ kind, title, sub, fetchFn, applyFn }) {
  const seq = ++previewLoadSeq;
  previewState = null;
  if ($('preview-backdrop')) $('preview-backdrop').hidden = false;
  if ($('preview-drawer')) $('preview-drawer').hidden = false;
  if ($('preview-drawer-title')) $('preview-drawer-title').textContent = title || _L('治理预览', 'Governance Preview');
  if ($('preview-drawer-sub')) $('preview-drawer-sub').textContent = sub || _L('零写盘模拟预览', 'Dry-run preview (no disk writes)');
  if ($('preview-meta-box')) $('preview-meta-box').hidden = true;
  if ($('preview-toolbar')) $('preview-toolbar').hidden = true;
  if ($('preview-apply-btn')) $('preview-apply-btn').hidden = true;
  if ($('preview-body')) $('preview-body').innerHTML = `<div class="empty">${esc(_L('正在调用 Stage-2 模拟预览（不修改任何磁盘文件）…', 'Running Stage-2 dry-run preview (no files modified)…'))}</div>`;

  try {
    const payload = await fetchFn();
    if (seq !== previewLoadSeq) return;
    previewState = { kind, payload, tier: 'l1', applyFn };
    renderPreviewDrawerBody();
  } catch (e) {
    if (seq !== previewLoadSeq) return;
    if ($('preview-body')) $('preview-body').innerHTML = `<div class="empty" style="color:var(--danger)">${esc(_L('预览失败：', 'Preview failed: '))}${esc(e.message || String(e))}</div>`;
    report(e);
  }
}

if (HAS_DOM) {
  if ($('close-preview-btn')) $('close-preview-btn').onclick = closePreviewDrawer;
  if ($('preview-backdrop')) $('preview-backdrop').onclick = closePreviewDrawer;
  if ($('preview-tier-l1')) $('preview-tier-l1').onclick = () => { if (previewState) { previewState.tier = 'l1'; renderPreviewDrawerBody(); } };
  if ($('preview-tier-l0')) $('preview-tier-l0').onclick = () => { if (previewState) { previewState.tier = 'l0'; renderPreviewDrawerBody(); } };
  if ($('preview-apply-btn')) {
    $('preview-apply-btn').onclick = async () => {
      if (!previewState || typeof previewState.applyFn !== 'function') return;
      const btn = $('preview-apply-btn');
      const oldTxt = btn.textContent;
      btn.disabled = true;
      btn.textContent = _L('执行中…', 'Applying…');
      try {
        await previewState.applyFn(previewState.payload);
        closePreviewDrawer();
      } catch (e) {
        btn.disabled = false;
        btn.textContent = oldTxt;
        report(e);
      }
    };
  }
}

function syncActiveGroupTitlesFromTree() {
  if (treeData && treeData.l1 && Array.isArray(treeData.l1.task_groups)) {
    activeGroupTitles = treeData.l1.task_groups.map(g => g.title).filter(Boolean);
  }
}

async function ensureActiveGroupTitles() {
  if (activeGroupTitles.length) return activeGroupTitles;
  try {
    const t = await api('tree');
    if (t && t.l1 && Array.isArray(t.l1.task_groups)) {
      activeGroupTitles = t.l1.task_groups.map(g => g.title).filter(Boolean);
    }
  } catch (e) {}
  return activeGroupTitles;
}

async function attachRecordToGroup(recordId, groupTitle) {
  const cleanGroup = String(groupTitle || '').trim();
  if (!recordId || !cleanGroup) {
    message(_L('请先选择要挂载的目标 L1 章节', 'Select a target L1 task group first'));
    return;
  }
  try {
    const res = await api(`memories/${encodeURIComponent(recordId)}/attach`, 'POST', { group_title: cleanGroup });
    if (treeData) await loadTree();
    if ($('privacy') && !$('privacy').hidden) await loadPrivacy({ skipActionSync: true });
    await refreshSidebarCounts({ skipActionSync: true });
    message(res && res.already_linked
      ? _L(`该记录已存在于「${cleanGroup}」章节引用中`, `Record is already linked in "${cleanGroup}"`)
      : _L(`已将记录挂载至 # Task Group: ${cleanGroup}`, `Attached record to # Task Group: ${cleanGroup}`));
  } catch (e) {
    report(e);
  }
}

function renderEditorAttachControls(rec) {
  const box = $('attach-group-box');
  const sel = $('attach-group-select');
  if (!box || !sel) return;
  const canAttach = Boolean(rec && rec.id && rec.category && rec.category !== 'task_group' && rec.is_active);
  if (!canAttach || !activeGroupTitles.length) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const curVal = sel.value;
  sel.innerHTML = activeGroupTitles.map(title =>
    `<option value="${esc(title)}"${title === curVal ? ' selected' : ''}># Task Group: ${esc(title)}</option>`
  ).join('');
}

function parseRuleTextarea(text) {
  const out = [], all = String(text || '').split('\n');
  all.forEach((line, i) => {
    if (out.length && (/^ {2,}|^\t/.test(line) || (!line.trim() && i + 1 < all.length && /^ {2,}|^\t/.test(all[i + 1])))) {
      out[out.length - 1] += '\n' + line;
    } else if (line.trim()) {
      out.push(line.trim().replace(/^[-*+]\s+/, ''));
    }
  });
  return out;
}

const VALID_VIEWS = ['explorer', 'memories', 'rules', 'privacy', 'importer'];

function saveSessionState(key, val) {
  try { if (typeof sessionStorage !== 'undefined') sessionStorage.setItem(key, val); } catch (e) {}
}

function loadSessionState(key) {
  try { return typeof sessionStorage !== 'undefined' ? sessionStorage.getItem(key) : null; } catch (e) { return null; }
}

function switchView(target, opts = {}) {
  if (!VALID_VIEWS.includes(target)) target = 'explorer';
  saveSessionState('trimemory_view', target);
  if (typeof window !== 'undefined' && window.location && window.location.hash !== '#' + target) {
    try { window.history.replaceState(null, '', '#' + target); } catch (e) {}
  }
  if (HAS_DOM) {
    document.querySelectorAll('.nav-btn').forEach(b => b.classList.toggle('active', b.dataset.target === target));
    document.querySelectorAll('.view').forEach(v => v.hidden = v.id !== target);
  }
  if (target === 'explorer') loadTree().catch(report);
  if (target === 'memories') loadMemories(!opts.skipAutoSelect).catch(report);
  if (target === 'rules') loadRules().catch(report);
  if (target === 'privacy') loadPrivacy().catch(report);
  if (target === 'importer') loadImporter().catch(report);
}

function startNewMemory(defaultCategory = 'note') {
  if (typeof detailLoadSeq === 'number') detailLoadSeq++;
  if (current && current.id) lastSelectedId = current.id;
  isCreatingNew = true;
  current = null;
  switchView('memories', { skipAutoSelect: true });
  fill();
  if ($('edit-category')) $('edit-category').value = defaultCategory;
  updateCategoryHint();
  if ($('title') && typeof $('title').focus === 'function') $('title').focus();
}

if (HAS_DOM) {
  document.querySelectorAll('.nav-btn').forEach(btn => {
    btn.onclick = () => {
      if (btn.dataset.target === 'memories') isCreatingNew = false;
      switchView(btn.dataset.target);
    };
  });
  if ($('tree-jump-search')) {
    $('tree-jump-search').onclick = () => { isCreatingNew = false; switchView('memories'); setTimeout(() => { if ($('q')) $('q').focus(); }, 40); };
  }
  if ($('tree-new-btn')) $('tree-new-btn').onclick = () => startNewMemory('note');
  if ($('open-history-btn')) {
    $('open-history-btn').onclick = () => openHistoryDrawer(activeTier === 'l0' ? 'l0' : 'l1');
  }
  if ($('rules-open-history')) {
    $('rules-open-history').onclick = () => openHistoryDrawer('l0');
  }
  if ($('close-history-btn')) $('close-history-btn').onclick = closeHistoryDrawer;
  if ($('history-backdrop')) $('history-backdrop').onclick = closeHistoryDrawer;
  if ($('history-stamp-select')) {
    $('history-stamp-select').addEventListener('change', () => {
      openHistoryDrawer(activeHistoryTier, $('history-stamp-select').value);
    });
  }
  if ($('history-tier-l1')) {
    $('history-tier-l1').onclick = () => { activeHistoryTier = 'l1'; renderHistoryDrawerBody(); };
  }
  if ($('history-tier-l0')) {
    $('history-tier-l0').onclick = () => { activeHistoryTier = 'l0'; renderHistoryDrawerBody(); };
  }
  if ($('rules-view-l0-doc')) {
    $('rules-view-l0-doc').onclick = () => {
      activeTier = 'l0';
      const rv = activeRuleView || 'shared';
      activeL0View = rv.endsWith('_only') ? rv.slice(0, -5) : rv;
      selectedTreeKey = 'l0:doc';
      switchView('explorer');
    };
  }
  if ($('refresh-tree')) {
    $('refresh-tree').onclick = () => loadTree().then(() => message(_L('结构树已刷新', 'Tree refreshed'))).catch(report);
  }
  document.querySelectorAll('[data-l0-view]').forEach(btn => {
    btn.onclick = () => {
      activeL0View = btn.dataset.l0View;
      if (selectedTreeKey.startsWith('l0:sec:') || selectedTreeKey.startsWith('l0:proj:')) {
        selectedTreeKey = 'l0:doc';
      }
      renderTree();
      renderInspector();
    };
  });
}

// ==================== 1. Exclusive Tier Selection & True Parent -> Child Tree ====================
function selectTier(tier) {
  activeTier = tier;
  if (!treeData) return;
  if (tier === 'l0' && !selectedTreeKey.startsWith('l0:')) {
    selectedTreeKey = 'l0:doc';
  } else if (tier === 'l1' && !selectedTreeKey.startsWith('l1:') && !isL1RecordKey(selectedTreeKey)) {
    selectedTreeKey = 'l1:doc';
  } else if (tier === 'l2' && !selectedTreeKey.startsWith('l2:') && (!selectedTreeKey.startsWith('rec:') || isL1RecordKey(selectedTreeKey))) {
    const firstL2 = [...(treeData.l2.notes || []), ...(treeData.l2.rollouts || []), ...(treeData.l2.runbooks || [])][0];
    selectedTreeKey = firstL2 ? 'rec:' + firstL2.id : 'l2:dir:notes';
  }
  renderTree();
  renderInspector();
}

function isL1RecordKey(key) {
  if (!key.startsWith('rec:') || !treeData) return false;
  const id = key.slice(4);
  return (treeData.l1.task_groups || []).some(g => g.id === id) ||
         (treeData.l1.archived_groups || []).some(g => g.id === id);
}

if (HAS_DOM) {
  if ($('tier-card-l0')) $('tier-card-l0').onclick = () => selectTier('l0');
  if ($('tier-card-l1')) $('tier-card-l1').onclick = () => selectTier('l1');
  if ($('tier-card-l2')) $('tier-card-l2').onclick = () => selectTier('l2');
  if ($('tree-filter')) $('tree-filter').addEventListener('input', () => renderTree());
}

let treeLoadSeq = 0;

async function loadTree() {
  const seq = ++treeLoadSeq;
  const nextTree = await api('tree');
  if (seq !== treeLoadSeq) return;
  treeData = nextTree;
  syncActiveGroupTitlesFromTree();
  if (treeData.memory_home && $('home-path')) $('home-path').textContent = treeData.memory_home;
  if (!activeL0View) activeL0View = treeData.default_l0_view || 'shared';
  renderTree();
  renderInspector();
  if (current && current.id) renderEditorAttachControls(current);
}

function matchFilter(text) {
  const q = (($('tree-filter') && $('tree-filter').value) || '').trim().toLowerCase();
  return !q || String(text || '').toLowerCase().includes(q);
}

function renderRootGroup({ collapseKey, selectKey, title, subtitle, badgeHtml, childrenHtml }) {
  const isCollapsed = Boolean(collapsedNodes[collapseKey]);
  const isSelected = selectKey && selectedTreeKey === selectKey;
  return `<div class="tree-root-group">
    <div class="tree-root-row ${isSelected ? 'selected' : ''}">
      <button class="tree-chevron-btn" data-collapse="${esc(collapseKey)}" type="button" title="${esc(_L('展开/收起', 'Expand / Collapse'))}">${isCollapsed ? '▸' : '▾'}</button>
      <button class="tree-root-main" data-select="${esc(selectKey || '')}" data-collapse-fallback="${esc(collapseKey)}" type="button">
        <div class="tree-root-title">
          <span class="truncate">${title}</span>
          ${badgeHtml || ''}
        </div>
        ${subtitle ? `<div class="tree-root-sub">${subtitle}</div>` : ''}
      </button>
    </div>
    ${!isCollapsed && childrenHtml ? `<div class="tree-branch">${childrenHtml}</div>` : ''}
  </div>`;
}

function renderChildLeaf({ key, title, subtitle, badgeHtml }) {
  return `<div class="tree-child-wrap">
    <button class="tree-leaf ${selectedTreeKey === key ? 'selected' : ''}" data-select="${esc(key)}" type="button">
      <div class="node-row-top">
        <span class="truncate">${title}</span>
        ${badgeHtml || ''}
      </div>
      ${subtitle ? `<div class="node-row-sub">${subtitle}</div>` : ''}
    </button>
  </div>`;
}

function renderConsolidationBannerHtml(tier) {
  const cons = treeData && treeData.consolidation;
  if (!cons || !cons.changelog) return '';
  const firstLine = String(cons.changelog).split('\n')[0];
  const dt = fmtDate(cons.updated_at);
  return `<div class="consolidation-banner">
    <div class="consolidation-banner-text" title="${esc(cons.changelog)}">
      <strong>${esc(_L('最近归并', 'Last Consolidation'))}${dt ? ` (${esc(dt)})` : ''}${esc(_L('：', ': '))}</strong>${esc(firstLine)}
    </div>
    <button class="btn sm" data-open-diff="${esc(tier)}" type="button">${esc(_L('对比快照 Diff', 'View Diff'))}</button>
  </div>`;
}

function renderTree() {
  if (!treeData || !HAS_DOM) return;
  ['l0', 'l1', 'l2'].forEach(t => {
    if ($('tier-card-' + t)) $('tier-card-' + t).classList.toggle('active-tier', t === activeTier);
  });
  if ($('explorer-l0-view-bar')) $('explorer-l0-view-bar').hidden = activeTier !== 'l0';

  const curView = activeL0View || treeData.default_l0_view || 'shared';
  const vMeta = l0ViewMeta(curView);
  const l0 = currentL0Obj();
  const targetDetails = treeData.instruction_target_details || (treeData.instruction_targets || []).map(t => ({ target: t, view: 'shared' }));
  const hasAgySync = targetDetails.some(d => d.view === 'agy');
  const hasCodexSync = targetDetails.some(d => d.view === 'codex');
  if ($('explorer-agy-sync-tag')) {
    $('explorer-agy-sync-tag').textContent = hasAgySync ? _L('已启用同步', 'Sync On') : _L('合成视图', 'Compiled');
  }
  const codexBtnLabel = document.querySelector('[data-l0-view="codex"] span:first-child');
  if (codexBtnLabel) {
    codexBtnLabel.textContent = hasCodexSync ? 'Codex' : _L('Codex 预览', 'Codex Preview');
  }
  if ($('explorer-codex-sync-tag')) {
    $('explorer-codex-sync-tag').textContent = hasCodexSync ? _L('已启用同步', 'Sync On') : _L('仅本地预览', 'Local Only');
  }
  document.querySelectorAll('[data-l0-view]').forEach(b => b.classList.toggle('active', b.dataset.l0View === curView));
  if ($('explorer-l0-view-file')) $('explorer-l0-view-file').innerHTML = `<code>${esc(l0.path || vMeta.file)}</code>`;
  if ($('explorer-l0-view-desc')) $('explorer-l0-view-desc').innerHTML = vMeta.desc;

  const tierTitles = {
    l0: `L0 · ${vMeta.label}`,
    l1: _L('L1 · MEMORY.md 章节树', 'L1 · MEMORY.md Groups'),
    l2: _L('L2 · 物理目录树', 'L2 · Files on Disk'),
  };
  if ($('tree-pane-title')) $('tree-pane-title').textContent = tierTitles[activeTier];

  const { l1, l2 } = treeData;
  let html = '';

  if (activeTier === 'l0') {
    const allSecs = l0.sections || [];
    const secEntries = allSecs.map((s, origIdx) => {
      const subProjects = (s.projects || [])
        .map((p, origPIdx) => ({ p, origPIdx }))
        .filter(({ p }) => matchFilter(p.name + ' ' + (p.display_name || '') + ' ' + (p.workspace_hint || '') + ' ' + p.body));
      const selfMatches = matchFilter(s.heading + ' ' + (s.zh_label || '') + ' ' + s.body);
      return { s, origIdx, subProjects, visible: selfMatches || subProjects.length > 0 };
    }).filter(entry => entry.visible);

    const secChildren = secEntries.map(({ s, origIdx, subProjects }) => {
      const subKey = `l0:sec:${origIdx}`;
      const hasSubs = subProjects.length > 0;
      const subCollapsed = Boolean(collapsedNodes[subKey]);

      const grandChildren = hasSubs && !subCollapsed ? `<div class="tree-branch-nested">
        ${subProjects.map(({ p, origPIdx }) => renderChildLeaf({
          key: `l0:proj:${origIdx}:${origPIdx}`,
          title: `${SVG.folder} <span>${esc(p.display_name || p.name)}</span>`,
          subtitle: p.workspace_hint
            ? _L(`${esc(p.workspace_hint)} · ${p.pointer_count} 篇`, `${esc(p.workspace_hint)} · ${p.pointer_count} link(s)`)
            : _L(`指向 ${p.pointer_count} 篇底层文档`, `Links to ${p.pointer_count} record(s)`),
          badgeHtml: `<span class="badge cat-rollout">${p.pointer_count}</span>`,
        })).join('')}
      </div>` : '';

      const projCount = (s.projects || []).length;
      const bulletCount = typeof s.bullet_count === 'number'
        ? s.bullet_count
        : (String(s.body || '').match(/^[ \t]{0,3}[-*+][ \t]+/gm) || []).length;
      const secHint = projCount > 0
        ? _L(`包含 ${projCount} 个三级项目索引子项`, `${projCount} project route${projCount === 1 ? '' : 's'}`)
        : (bulletCount > 0
          ? _L(`包含 ${bulletCount} 条规则条目`, `${bulletCount} rule${bulletCount === 1 ? '' : 's'}`)
          : _L('文本段落章节', 'Text section'));

      return `<div class="tree-child-wrap">
        <button class="tree-leaf ${selectedTreeKey === subKey ? 'selected' : ''}" data-select="${esc(subKey)}" type="button">
          <div class="node-row-top">
            <span class="truncate">${SVG.sec} <span>## ${esc(s.heading)}${_getLang() === 'zh' && s.zh_label ? ` · ${esc(s.zh_label)}` : ''}</span></span>
          </div>
          <div class="node-row-sub">${esc(secHint)}</div>
        </button>
        ${grandChildren}
      </div>`;
    }).join('');

    const targetChildren = targetDetails
      .map((d, origIdx) => ({ d, origIdx }))
      .filter(({ d }) => matchFilter(d.target + ' ' + d.view))
      .map(({ d, origIdx }) => {
        const tvLabel = l0ViewMeta(d.view).label || d.view;
        return renderChildLeaf({
          key: `l0:target:${origIdx}`,
          title: `${SVG.link} <span>${esc(d.target.split('/').slice(-2).join('/'))}</span>`,
          subtitle: `${esc(tvLabel)} · <code>${esc(d.target)}</code>`,
          badgeHtml: `<span class="badge cat-tip">${esc(_L('目标', 'Target'))}</span>`,
        });
      }).join('');

    html = [
      renderRootGroup({
        collapseKey: 'l0:root:doc',
        selectKey: 'l0:doc',
        title: `${SVG.doc} <span>${esc(l0.path || vMeta.file)}</span>`,
        subtitle: _L(`${vMeta.label}主文档`, `${vMeta.label} document`),
        badgeHtml: `<span class="badge cat-preference">${esc(_L(`${allSecs.length} 节`, `${allSecs.length} section${allSecs.length === 1 ? '' : 's'}`))}</span>`,
        childrenHtml: secChildren || `<div class="subtle" style="padding:6px 8px">${esc(_L('无匹配子章节', 'No matching sections'))}</div>`,
      }),
      renderRootGroup({
        collapseKey: 'l0:root:managed',
        selectKey: 'l0:managed',
        title: `${SVG.link} <span>${esc(_L('AGENTS.md 受控同步块', 'AGENTS.md Managed Block'))}</span>`,
        subtitle: _L(`由 ${vMeta.label} 生成`, `Rendered from ${vMeta.label}`),
        badgeHtml: `<span class="badge cat-tip">${esc(_L(`${targetDetails.length} 目标`, `${targetDetails.length} target(s)`))}</span>`,
        childrenHtml: targetChildren || `<div class="subtle" style="padding:6px 8px">${esc(_L('未配置外部同步目标', 'No sync targets configured'))}</div>`,
      }),
    ].join('');
  } else if (activeTier === 'l1') {
    const activeGroups = (l1.task_groups || []).filter(g => matchFilter(g.title + ' ' + g.summary));
    const archivedGroups = (l1.archived_groups || []).filter(g => matchFilter(g.title + ' ' + g.summary));

    const groupChildren = activeGroups.map(g => renderChildLeaf({
      key: 'rec:' + g.id,
      title: `${SVG.sec} <span>${esc(g.title)}</span>`,
      subtitle: g.workspace ? `<code>${esc(g.workspace)}</code>` : _L('<code># Task Group</code> 子章节', '<code># Task Group</code> section'),
      badgeHtml: '',
    })).join('');

    const archBlock = archivedGroups.length ? `<div class="tree-child-wrap">
      <button class="tree-subroot" data-collapse="l1:arch" type="button">
        <span class="truncate">${collapsedNodes['l1:arch'] ? '▸' : '▾'} ${SVG.archive} <span>${esc(_L('已归档章节', 'Archived Groups'))}</span></span>
        <span class="badge cat-rollout">${archivedGroups.length}</span>
      </button>
      ${!collapsedNodes['l1:arch'] ? `<div class="tree-branch-nested">
        ${archivedGroups.map(g => renderChildLeaf({
          key: 'rec:' + g.id,
          title: `${SVG.archive} <span>${esc(g.title)}</span>`,
          subtitle: _L('已归档停用', 'Archived'),
          badgeHtml: `<span class="badge cat-note">${esc(_L('归档', 'Archived'))}</span>`,
        })).join('')}
      </div>` : ''}
    </div>` : '';

    html = renderRootGroup({
      collapseKey: 'l1:root:doc',
      selectKey: 'l1:doc',
      title: `${SVG.doc} <span>MEMORY.md</span>`,
      subtitle: _L('knowledge_base/memory.md · 主题经验主手册', 'knowledge_base/memory.md · Topic Handbook'),
      badgeHtml: `<span class="badge cat-task_group">${esc(_L(`${activeGroups.length} 章节`, `${activeGroups.length} group(s)`))}</span>`,
      childrenHtml: (groupChildren + archBlock) || `<div class="subtle" style="padding:6px 8px">${esc(_L('暂无子章节', 'No task groups yet'))}</div>`,
    });
  } else {
    const notes = (l2.notes || []).filter(r => matchFilter(r.title + ' ' + r.summary + ' ' + r.source_file + ' ' + r.applicability));
    const rollouts = (l2.rollouts || []).filter(r => matchFilter(r.title + ' ' + r.summary + ' ' + r.source_file + ' ' + r.applicability));
    const runbooks = (l2.runbooks || []).filter(r => matchFilter(r.title + ' ' + r.summary + ' ' + r.source_file + ' ' + r.applicability));
    const archived = (l2.archived || []).filter(r => matchFilter(r.title + ' ' + r.summary + ' ' + r.source_file + ' ' + r.applicability));

    const renderFileLeaves = (list, svgIcon) => list.map(r => {
      const cat = catMeta(r.category).label;
      const fname = (r.source_file || '').split('/').pop() || r.slug;
      return renderChildLeaf({
        key: 'rec:' + r.id,
        title: `${svgIcon} <span>${esc(r.title)}</span>`,
        subtitle: `<code>${esc(fname)}</code>`,
        badgeHtml: `<span class="badge cat-${esc(r.category)}">${esc(cat)}</span>`,
      });
    }).join('');

    const runbookPackages = runbooks.map(r => {
      const pkgName = (r.source_file || '').split('/')[1] || r.slug;
      const pkgCollapseKey = 'l2:rbpkg:' + r.id;
      const pkgCollapsed = Boolean(collapsedNodes[pkgCollapseKey]);
      const helpers = r.helper_details || [];

      const pkgFiles = !pkgCollapsed ? `<div class="tree-branch-nested">
        ${renderChildLeaf({
          key: 'rec:' + r.id,
          title: `${SVG.doc} <span>SKILL.md · ${esc(r.title)}</span>`,
          subtitle: _L('手册主文档', 'Primary runbook'),
          badgeHtml: '<span class="badge cat-runbook">SKILL</span>',
        })}
        ${helpers.map((h, hIdx) => renderChildLeaf({
          key: `l2:helper:${r.id}:${hIdx}`,
          title: `${SVG.code} <span>${esc(h.rel_to_pkg)}</span>`,
          subtitle: _L('附属脚本/资源（受保护）', 'Helper script / asset (protected)'),
          badgeHtml: '<span class="badge cat-rollout">Script</span>',
        })).join('')}
      </div>` : '';

      return `<div class="tree-child-wrap">
        <button class="tree-subroot" data-collapse="${esc(pkgCollapseKey)}" type="button">
          <span class="truncate">${pkgCollapsed ? '▸' : '▾'} ${SVG.folder} <span>${esc(pkgName)}/</span></span>
          <span class="badge cat-runbook">${1 + helpers.length}</span>
        </button>
        ${pkgFiles}
      </div>`;
    }).join('');

    html = [
      renderRootGroup({
        collapseKey: 'l2:notes',
        selectKey: 'l2:dir:notes',
        title: `${SVG.folder} <span>notes/</span>`,
        subtitle: _L('笔记 · 偏好 · 准则 · 排障经验', 'Notes · Preferences · Tips · Troubleshooting'),
        badgeHtml: `<span class="badge cat-troubleshooting">${notes.length}</span>`,
        childrenHtml: renderFileLeaves(notes, SVG.doc) || `<div class="subtle" style="padding:6px 8px">${esc(_L('暂无文档', 'No files'))}</div>`,
      }),
      renderRootGroup({
        collapseKey: 'l2:rollouts',
        selectKey: 'l2:dir:rollouts',
        title: `${SVG.folder} <span>rollouts/</span>`,
        subtitle: _L('自动提炼的会话复盘档案', 'Distilled session rollouts'),
        badgeHtml: `<span class="badge cat-rollout">${rollouts.length}</span>`,
        childrenHtml: renderFileLeaves(rollouts, SVG.doc) || `<div class="subtle" style="padding:6px 8px">${esc(_L('暂无文档', 'No files'))}</div>`,
      }),
      renderRootGroup({
        collapseKey: 'l2:runbooks',
        selectKey: 'l2:dir:runbooks',
        title: `${SVG.folder} <span>runbooks/</span>`,
        subtitle: _L('标准运维手册包 (SKILL.md + 脚本)', 'Runbook packages (SKILL.md + scripts)'),
        badgeHtml: `<span class="badge cat-runbook">${runbooks.length}</span>`,
        childrenHtml: runbookPackages || `<div class="subtle" style="padding:6px 8px">${esc(_L('暂无手册包', 'No runbooks'))}</div>`,
      }),
      renderRootGroup({
        collapseKey: 'l2:archive',
        selectKey: 'l2:dir:archive',
        title: `${SVG.archive} <span>archive/</span>`,
        subtitle: _L('已停用或被取代的历史记录', 'Archived or superseded records'),
        badgeHtml: `<span class="badge cat-note">${archived.length}</span>`,
        childrenHtml: renderFileLeaves(archived, SVG.archive) || `<div class="subtle" style="padding:6px 8px">${esc(_L('暂无归档', 'No archived records'))}</div>`,
      }),
    ].join('');
  }

  const treeContainer = $('tree-container');
  if (!treeContainer) return;
  treeContainer.innerHTML = html;

  treeContainer.querySelectorAll('[data-collapse]').forEach(btn => {
    btn.onclick = e => {
      e.stopPropagation();
      const k = btn.dataset.collapse;
      collapsedNodes[k] = !collapsedNodes[k];
      renderTree();
    };
  });

  treeContainer.querySelectorAll('[data-select]').forEach(btn => {
    btn.onclick = () => {
      const k = btn.dataset.select;
      if (k) {
        selectedTreeKey = k;
        renderTree();
        renderInspector();
      } else if (btn.dataset.collapseFallback) {
        const ck = btn.dataset.collapseFallback;
        collapsedNodes[ck] = !collapsedNodes[ck];
        renderTree();
      }
    };
  });
}

function findTreeRecord(id) {
  if (!treeData) return null;
  const all = [
    ...(treeData.l1.task_groups || []),
    ...(treeData.l1.archived_groups || []),
    ...(treeData.l2.notes || []),
    ...(treeData.l2.rollouts || []),
    ...(treeData.l2.runbooks || []),
    ...(treeData.l2.archived || []),
  ];
  return all.find(x => x.id === id) || null;
}

function bindInspectorDiffButtons() {
  const body = $('inspector-body');
  if (!body || typeof body.querySelectorAll !== 'function') return;
  body.querySelectorAll('[data-open-diff]').forEach(btn => {
    btn.onclick = () => openHistoryDrawer(btn.dataset.openDiff || 'l1');
  });
}

function renderInspector() {
  if (!treeData || !HAS_DOM || !$('inspector-body')) return;
  const { l1, l2 } = treeData;
  const curView = activeL0View || treeData.default_l0_view || 'shared';
  const vMeta = l0ViewMeta(curView);
  const l0 = currentL0Obj();
  const l0Path = l0.path || vMeta.file;

  const qIns = sel => (typeof $('inspector-body').querySelector === 'function' ? $('inspector-body').querySelector(sel) : null);
  const bindIns = (sel, handler) => { const el = qIns(sel); if (el) el.onclick = handler; };

  // L0 Root Document
  if (selectedTreeKey === 'l0:doc') {
    $('inspector-title').textContent = `${vMeta.label} · ${l0Path}`;
    $('inspector-badge').innerHTML = `<span class="tier-tag tier-l0">${esc(_L('L0 全文', 'L0 Full'))}</span>`;
    const isClientCompiled = curView === 'agy' || curView === 'codex';
    const exclusiveBtn = isClientCompiled
      ? `<button class="btn" data-ins="edit-exclusive-rules" type="button">${esc(_L(`编辑 ${curView === 'agy' ? 'AGY' : 'Codex'} 专属规则源`, `Edit ${curView === 'agy' ? 'AGY' : 'Codex'} Overlay`))}</button>`
      : '';
    $('inspector-body').innerHTML = `
      <div class="breadcrumb-bar">
        <div><strong>L0</strong> <span>/</span> <strong>${esc(vMeta.label)}</strong> <span>/</span> <code>${esc(l0Path)}</code></div>
        <span class="subtle">${esc(_L(`${l0.tips_count + l0.preferences_count} 条核心规则`, `${l0.tips_count + l0.preferences_count} core rule(s)`))}</span>
      </div>
      ${renderConsolidationBannerHtml('l0')}
      ${renderDocViewerHtml(l0.content || _L('（当前摘要为空）', '(Summary is empty)'))}
      <div class="actions">
        <button class="btn primary" data-ins="edit-rules" type="button">${esc(isClientCompiled ? _L('管理规则来源', 'Manage Rule Sources') : _L('编辑通用底座核心规则', 'Edit Shared Base Rules'))} (${l0.tips_count + l0.preferences_count})</button>
        ${exclusiveBtn}
        <button class="btn" data-ins="preview-block" type="button">${esc(_L('预览 AGENTS.md 受控同步块', 'Preview AGENTS.md Managed Block'))}</button>
      </div>`;
    bindIns('[data-ins="edit-rules"]', () => { activeRuleView = curView; switchView('rules'); });
    bindIns('[data-ins="edit-exclusive-rules"]', () => { activeRuleView = curView + '_only'; switchView('rules'); });
    bindIns('[data-ins="preview-block"]', () => { selectedTreeKey = 'l0:managed'; renderTree(); renderInspector(); });
    bindInspectorDiffButtons();
    return;
  }

  // L0 Child Section (## ...)
  if (selectedTreeKey.startsWith('l0:sec:')) {
    const idx = Number(selectedTreeKey.split(':')[2]);
    const sec = (l0.sections || [])[idx];
    if (!sec) { selectedTreeKey = 'l0:doc'; renderInspector(); return; }
    const isRuleSec = sec.heading === 'General Tips' || sec.heading === 'User preferences';
    const isClientCompiled = curView === 'agy' || curView === 'codex';
    $('inspector-title').textContent = `## ${sec.heading}`;
    $('inspector-badge').innerHTML = `<span class="badge cat-preference">${esc(_L('L0 子章节', 'L0 Section'))}</span>`;
    $('inspector-body').innerHTML = `
      <div class="breadcrumb-bar">
        <div><strong>L0</strong> <span>/</span> <code>${esc(l0Path)}</code> <span>/</span> <strong>## ${esc(sec.heading)}</strong></div>
        <span class="subtle">${esc(_getLang() === 'zh' ? sec.explain : (sec.heading || ''))}</span>
      </div>
      ${renderDocViewerHtml(`## ${sec.heading}\n${sec.body}`)}
      <div class="actions">
        ${isRuleSec ? `<button class="btn primary" data-ins="sec-edit-rule" type="button">${esc(isClientCompiled ? _L('在「核心规则」中按源维护', 'Manage in Core Rules') : _L('在「核心规则」中编辑', 'Edit in Core Rules'))}</button>` : ''}
        ${isRuleSec && isClientCompiled ? `<button class="btn" data-ins="sec-edit-exclusive" type="button">${esc(_L(`编辑 ${curView === 'agy' ? 'AGY' : 'Codex'} 专属源`, `Edit ${curView === 'agy' ? 'AGY' : 'Codex'} Overlay`))}</button>` : ''}
        <button class="btn" data-ins="back-l0" type="button">${esc(_L(`↑ 返回 ${vMeta.label}全文`, `↑ Back to ${vMeta.label}`))}</button>
      </div>`;
    if (isRuleSec) bindIns('[data-ins="sec-edit-rule"]', () => { activeRuleView = curView; switchView('rules'); });
    bindIns('[data-ins="sec-edit-exclusive"]', () => { activeRuleView = curView + '_only'; switchView('rules'); });
    bindIns('[data-ins="back-l0"]', () => { selectedTreeKey = 'l0:doc'; renderTree(); renderInspector(); });
    return;
  }

  // L0 Grandchild Project Routing Entry (### ...)
  if (selectedTreeKey.startsWith('l0:proj:')) {
    const [, , sIdx, pIdx] = selectedTreeKey.split(':');
    const sec = (l0.sections || [])[Number(sIdx)];
    const proj = sec && (sec.projects || [])[Number(pIdx)];
    if (!proj) { selectedTreeKey = 'l0:doc'; renderInspector(); return; }
    $('inspector-title').textContent = `### ${proj.display_name || proj.name}`;
    $('inspector-badge').innerHTML = `<span class="badge cat-rollout">${esc(_L('L0 路由指针', 'L0 Route'))}</span>`;
    const jumpBtns = (proj.pointers || []).map(ptr => {
      const isL1Ptr = ptr === 'MEMORY.md' || ptr === 'knowledge_base/memory.md';
      return `<button class="btn sm" data-jump-ptr="${esc(ptr)}" type="button">${esc(isL1Ptr ? _L('跳转 L1：', 'Open L1: ') : _L('跳转 L2：', 'Open L2: '))}${esc(ptr)}</button>`;
    }).join(' ');
    $('inspector-body').innerHTML = `
      <div class="breadcrumb-bar">
        <div><strong>L0</strong> <span>/</span> <code>## What's in Memory</code> <span>/</span> <strong>### ${esc(proj.display_name || proj.name)}</strong></div>
        ${proj.workspace_hint ? `<code>${esc(proj.workspace_hint)}</code>` : ''}
      </div>
      ${renderDocViewerHtml(`### ${proj.name}\n${proj.body}`)}
      <div class="actions">
        ${jumpBtns}
        <button class="btn" data-ins="go-l1-from-proj" type="button">${esc(_L('切换到 L1 主题手册 →', 'Switch to L1 Handbook →'))}</button>
      </div>`;
    bindIns('[data-ins="go-l1-from-proj"]', () => selectTier('l1'));
    $('inspector-body').querySelectorAll('[data-jump-ptr]').forEach(b => {
      b.onclick = () => {
        const rel = b.dataset.jumpPtr;
        if (rel === 'MEMORY.md' || rel === 'knowledge_base/memory.md') {
          activeTier = 'l1';
          selectedTreeKey = 'l1:doc';
          renderTree();
          renderInspector();
          return;
        }
        const allL2 = [...(l2.notes || []), ...(l2.rollouts || []), ...(l2.runbooks || [])];
        const hit = allL2.find(r => r.source_file === rel || ('rollout_summaries/' + (r.source_file || '').split('/').pop()) === rel || ('skills/' + (r.source_file || '').slice(9)) === rel);
        if (hit) {
          activeTier = 'l2';
          selectedTreeKey = 'rec:' + hit.id;
          renderTree();
          renderInspector();
        } else {
          message(_L('未在当前活跃 L2 列表中找到对应路径：', 'Path not found in active L2 records: ') + rel);
        }
      };
    });
    return;
  }

  // L0 Managed Block & Targets
  if (selectedTreeKey === 'l0:managed' || selectedTreeKey.startsWith('l0:target:')) {
    const targetDetails = treeData.instruction_target_details || (treeData.instruction_targets || []).map(t => ({ target: t, view: 'shared' }));
    const selTarget = selectedTreeKey.startsWith('l0:target:')
      ? targetDetails[Number(selectedTreeKey.split(':')[2])]
      : null;
    if (selectedTreeKey.startsWith('l0:target:') && !selTarget) {
      selectedTreeKey = 'l0:managed';
      renderInspector();
      return;
    }
    const previewViewKey = selTarget ? (selTarget.view || 'shared') : curView;
    const previewMeta = l0ViewMeta(previewViewKey);
    const previewL0 = (treeData.l0_views && treeData.l0_views[previewViewKey]) || l0;
    $('inspector-title').textContent = selTarget
      ? `${_L('同步目标', 'Sync Target')} · ${selTarget.target.split('/').slice(-2).join('/')}`
      : `${_L('AGENTS.md 受控块预览', 'AGENTS.md Managed Block Preview')} (${previewMeta.label})`;
    $('inspector-badge').innerHTML = `<span class="badge cat-tip">${selTarget ? esc(previewMeta.label) : esc(_L('受控注入块', 'Managed Block'))}</span>`;
    const targets = targetDetails.map(d => {
      const tvLabel = l0ViewMeta(d.view).label || d.view;
      return `<span class="target-chip">${esc(d.target)} ← ${esc(tvLabel)}</span>`;
    }).join(' ');
    const budgetHtml = buildSyncBudgetsHtml(treeData);
    $('inspector-body').innerHTML = `
      <div class="breadcrumb-bar">
        <div><strong>L0</strong> <span>/</span> <strong>${esc(previewMeta.label)}</strong> <span>/</span> <strong>${selTarget ? esc(selTarget.target) : esc(_L('受控块', 'Managed Block'))}</strong></div>
        <div>${targets || `<span class="subtle">${esc(_L('未配置同步目标', 'No sync targets'))}</span>`}</div>
      </div>
      ${budgetHtml ? `<div>${budgetHtml}</div>` : ''}
      <div class="doc-viewer">${esc(previewL0.managed_block || '')}</div>
      <div class="actions">
        <button class="btn primary" id="ins-sync-now" data-ins="sync-now" type="button">${esc(_L('立即同步至已配置目标', 'Sync to Targets Now'))}</button>
      </div>`;
    lastRawDocText = String(previewL0.managed_block || '');
    bindIns('[data-ins="sync-now"]', () => runAction('sync-instructions'));
    $('inspector-body').querySelectorAll('[data-retry-sync]').forEach(b => {
      b.onclick = () => runAction('sync-instructions');
    });
    syncActionButtonsDom();
    return;
  }

  // L1 Root Document (MEMORY.md)
  if (selectedTreeKey === 'l1:doc') {
    const count = (l1.task_groups || []).length;
    $('inspector-title').textContent = _L('MEMORY.md · 主题经验主手册', 'MEMORY.md · Topic Handbook');
    $('inspector-badge').innerHTML = `<span class="tier-tag tier-l1">${esc(_L(`${count} 个章节`, `${count} group(s)`))}</span>`;
    $('inspector-body').innerHTML = `
      <div class="breadcrumb-bar">
        <div><strong>L1</strong> <span>/</span> <code>knowledge_base/memory.md</code></div>
        <span class="subtle">${esc(_L('左侧挂载各项目 # Task Group 子章节', 'Browse # Task Group project sections in the left tree'))}</span>
      </div>
      ${renderConsolidationBannerHtml('l1')}
      ${renderDocViewerHtml(l1.content || _L('（当前主手册为空，首次归并后自动生成）', '(Handbook is empty; generated automatically on first consolidation)'))}
      <div class="actions">
        <button class="btn primary" id="ins-consolidate-now" data-ins="consolidate-now" type="button">${esc(_L('立即归并待处理 L2 变更', 'Consolidate Pending L2 Now'))}</button>
        <button class="btn" data-open-diff="l1" type="button">${esc(_L('查看归并前后 Diff', 'View Consolidation Diff'))}</button>
      </div>`;
    bindIns('[data-ins="consolidate-now"]', () => runAction('consolidate'));
    bindInspectorDiffButtons();
    syncActionButtonsDom();
    return;
  }

  // L2 Directory Overview
  if (selectedTreeKey.startsWith('l2:dir:')) {
    const dirName = selectedTreeKey.slice(7);
    const dirMeta = {
      notes: { title: 'notes/', desc: _L('存放随手笔记、个人偏好、工程准则与排障经验等单篇 Markdown 文档。', 'Individual Markdown files for notes, preferences, tips, and troubleshooting.'), list: l2.notes || [], defaultCat: 'note' },
      rollouts: { title: 'rollouts/', desc: _L('存放后台从闲置对话中自动提炼出的单次任务复盘文档。', 'Session rollout summaries distilled automatically from idle conversations.'), list: l2.rollouts || [], defaultCat: 'rollout' },
      runbooks: { title: 'runbooks/', desc: _L('存放标准运维操作手册包，每个子目录包含 SKILL.md 与附属脚本。', 'Reusable operational runbook packages containing SKILL.md and helper scripts.'), list: l2.runbooks || [], defaultCat: 'runbook' },
      archive: { title: 'archive/', desc: _L('存放已停用或被新规则替代的历史记录，默认不参与日常检索与归并。', 'Archived or superseded records excluded from default search and consolidation.'), list: l2.archived || [], defaultCat: 'note' },
    }[dirName] || { title: dirName, desc: '', list: [], defaultCat: 'note' };

    $('inspector-title').textContent = `${_L('L2 目录', 'L2 Directory')} · ${dirMeta.title}`;
    $('inspector-badge').innerHTML = `<span class="tier-tag tier-l2">${esc(_L(`${dirMeta.list.length} 项`, `${dirMeta.list.length} item(s)`))}</span>`;
    $('inspector-body').innerHTML = `
      <div class="breadcrumb-bar">
        <div><strong>L2</strong> <span>/</span> <code>${esc(dirMeta.title)}</code></div>
        <span class="subtle">${esc(dirMeta.desc)}</span>
      </div>
      <div class="empty" style="flex:1;display:grid;place-items:center">
        <div>
          <div style="margin-bottom:10px;color:var(--ink-secondary);font-weight:550">${esc(_L(`${dirMeta.title} 目录下共有 ${dirMeta.list.length} 篇文档`, `${dirMeta.list.length} document(s) in ${dirMeta.title}`))}</div>
          <div class="subtle" style="margin-bottom:14px">${esc(_L('在左侧树中选择具体文档检视，或直接新建', 'Select a document on the left to inspect, or create a new one'))}</div>
          ${dirName !== 'archive' ? `<button class="btn primary" data-ins="new-in-dir" type="button">${esc(_L(`＋ 在 ${dirMeta.title} 下新建文档`, `+ New Document in ${dirMeta.title}`))}</button>` : ''}
        </div>
      </div>`;
    lastRawDocText = '';
    if (dirName !== 'archive') {
      bindIns('[data-ins="new-in-dir"]', () => startNewMemory(dirMeta.defaultCat));
    }
    return;
  }

  // L2 Runbook Helper Script Preview
  if (selectedTreeKey.startsWith('l2:helper:')) {
    const restKey = selectedTreeKey.slice('l2:helper:'.length);
    const sepIdx = restKey.lastIndexOf(':');
    const rbId = sepIdx > 0 ? restKey.slice(0, sepIdx) : '';
    const hIdx = sepIdx > 0 ? restKey.slice(sepIdx + 1) : '';
    const rb = (l2.runbooks || []).find(x => x.id === rbId);
    const helper = rb && (rb.helper_details || [])[Number(hIdx)];
    if (!rb || !helper) { selectedTreeKey = 'l2:dir:runbooks'; renderInspector(); return; }
    const pkgName = (rb.source_file || '').split('/')[1] || rb.slug;
    $('inspector-title').textContent = helper.rel_to_pkg;
    $('inspector-badge').innerHTML = `<span class="badge cat-rollout">${esc(_L('附属脚本（受保护）', 'Helper Script (Protected)'))}</span>`;
    lastRawDocText = String(helper.preview || '');
    $('inspector-body').innerHTML = `
      <div class="breadcrumb-bar">
        <div><strong>L2</strong> <span>/</span> <code>runbooks/${esc(pkgName)}/${esc(helper.rel_to_pkg)}</code></div>
        <span class="subtle">${esc(_L('修改或删除主手册 SKILL.md 时自动保留此文件', 'Preserved automatically when editing or deleting SKILL.md'))}</span>
      </div>
      <div class="doc-viewer">${esc(helper.preview || _L('（二进制或空文件）', '(Binary or empty file)'))}</div>
      <div class="actions">
        <button class="btn" data-ins="back-skill" type="button">${esc(_L('← 返回主手册 SKILL.md', '← Back to SKILL.md'))}</button>
      </div>`;
    bindIns('[data-ins="back-skill"]', () => { selectedTreeKey = 'rec:' + rb.id; renderTree(); renderInspector(); });
    return;
  }

  // L1 Child Chapter or L2 Child Document
  if (selectedTreeKey.startsWith('rec:')) {
    const rec = findTreeRecord(selectedTreeKey.slice(4));
    if (!rec) {
      selectedTreeKey = activeTier === 'l1' ? 'l1:doc' : 'l0:doc';
      renderInspector();
      return;
    }
    const isTaskGroup = rec.category === 'task_group';
    const catLabel = catMeta(rec.category).label;
    const srcLabel = agentLabel(rec.source_agent);
    let body = rec.raw_memory || rec.summary || '';
    try {
      const parsed = JSON.parse(body);
      if (parsed && typeof parsed === 'object' && ('rollout_summary' in parsed || 'promoted_from' in parsed)) {
        body = rec.summary || parsed.rollout_summary || '';
      }
    } catch (e) {}

    const parentCrumb = isTaskGroup
      ? `<strong>L1</strong> <span>/</span> <a href="#" data-ins="crumb-l1-parent" style="color:var(--accent);text-decoration:none;font-weight:600">MEMORY.md</a> <span>/</span> <strong># Task Group: ${esc(rec.title)}</strong>`
      : `<strong>L2</strong> <span>/</span> <code>${esc(rec.source_file || catMeta(rec.category).dir || '')}</code>`;

    $('inspector-title').textContent = rec.title;
    $('inspector-badge').innerHTML = renderRecordState(rec);

    const helperInfo = rec.helper_files && rec.helper_files.length
      ? `<div class="callout"><strong>${esc(_L('同包附属脚本：', 'Companion scripts: '))}</strong><code>${rec.helper_files.map(esc).join('</code> · <code>')}</code></div>`
      : '';

    $('inspector-body').innerHTML = `
      <div class="breadcrumb-bar">
        <div>${parentCrumb}</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
          <span class="badge cat-${esc(rec.category)}">${esc(catLabel)}</span>
          ${renderScopeBadge(rec.applicability, rec.category)}
          ${rec.recall_count > 0 ? `<span class="badge cat-preference" title="${esc(_L('通过 trimemory show 或离线读取累计次数', 'Recalls via trimemory show or offline session reads'))}">${esc(_L(`🔥 已召回 ${rec.recall_count} 次`, `🔥 ${rec.recall_count} recall(s)`))}</span>` : ''}
          ${isTaskGroup && body.length > 4000 ? `<span class="badge cat-troubleshooting" title="${esc(_L('单章节正文超过 4000 字符', 'Section exceeds 4,000 chars'))}">${esc(_L(`${body.length} 字`, `${body.length} chars`))}</span>` : ''}
          <span class="subtle">${esc(srcLabel)}${rec.updated_at ? ' · ' + esc(fmtDate(rec.updated_at)) : ''}</span>
        </div>
      </div>
      ${ (rec.workspace || rec.transcript_path) ? `<div class="meta" style="padding:0 2px">
        ${rec.workspace ? `<span>${esc(_L('项目：', 'Workspace: '))}<code>${esc(rec.workspace)}</code></span>` : ''}
        ${rec.transcript_path ? `<span>${esc(_L('日志：', 'Transcript: '))}<code>${esc(rec.transcript_path)}</code></span>` : ''}
      </div>` : '' }
      ${helperInfo}
      ${renderDocViewerHtml(body)}
      <div class="actions">
        ${isTaskGroup ? `<button class="btn" data-ins="up-l1" type="button">${esc(_L('↑ 查看 MEMORY.md 全文', '↑ View Full MEMORY.md'))}</button><button class="btn" data-open-diff="l1" type="button">${esc(_L('查看归并 Diff', 'View Diff'))}</button>` : `<button class="btn primary" data-ins="open-edit" type="button">${esc(_L('编辑文档', 'Edit Document'))}</button>`}
        <button class="btn" data-ins="toggle-archive" type="button">${esc(rec.is_active ? _L('归档停用', 'Archive') : _L('恢复启用', 'Restore'))}</button>
        ${isTaskGroup ? '' : `<button class="btn danger push" data-ins="del-rec" type="button">${esc(_L('永久删除', 'Delete Permanently'))}</button>`}
      </div>`;

    bindInspectorDiffButtons();
    if (isTaskGroup) {
      const goParent = e => { e.preventDefault(); selectedTreeKey = 'l1:doc'; renderTree(); renderInspector(); };
      bindIns('[data-ins="up-l1"]', goParent);
      bindIns('[data-ins="crumb-l1-parent"]', goParent);
    } else {
      bindIns('[data-ins="open-edit"]', async () => {
        isCreatingNew = false;
        switchView('memories', { skipAutoSelect: true });
        await selectRecord(rec.id);
      });
      bindIns('[data-ins="del-rec"]', async () => {
        if (!confirm(_L('确定永久删除这篇 L2 文档吗？', 'Permanently delete this L2 document?'))) return;
        try {
          await api('memories/' + encodeURIComponent(rec.id), 'DELETE');
          const nextL2 = [...(l2.notes || []), ...(l2.rollouts || []), ...(l2.runbooks || [])].find(x => x.id !== rec.id);
          selectedTreeKey = nextL2 ? 'rec:' + nextL2.id : 'l2:dir:notes';
          await loadTree();
          await refreshSidebarCounts();
          message(_L('文档已永久删除', 'Document permanently deleted'));
        } catch (e) { report(e); }
      });
    }
    bindIns('[data-ins="toggle-archive"]', async () => {
      try {
        await api('memories/' + encodeURIComponent(rec.id) + '/archive', 'POST', { active: !rec.is_active });
        await loadTree();
        await refreshSidebarCounts();
        message(!rec.is_active ? _L('已恢复启用', 'Restored') : _L('已归档停用', 'Archived'));
      } catch (e) { report(e); }
    });
  }
}

// ==================== 2. Hierarchical Search & Full Editor ====================
function updateCategoryHint() {
  const catEl = $('edit-category');
  const hintEl = $('category-hint');
  if (!catEl || !hintEl) return;
  const cat = catEl.value || 'note';
  hintEl.textContent = catMeta(cat).hint || '';
}
if ($('edit-category')) $('edit-category').addEventListener('change', updateCategoryHint);

function renderRecordState(x) {
  if (!x || !x.id) return `<span class="status-pill status-readonly">${esc(_L('正在新建 L2 文档', 'Creating new L2 record'))}</span>`;
  if (x.category === 'task_group') {
    const suffix = x.is_active ? '' : _L(' · 已归档', ' · Archived');
    return `<span class="status-pill status-readonly">${esc(_L('主题组（由 Stage-2 维护，正文只读，可归档/恢复）', 'Task Group (Stage-2 managed, read-only prose)'))}${esc(suffix)}</span>`;
  }
  if (!x.is_active) return `<span class="status-pill status-archived">${esc(_L('已归档停用', 'Archived'))}</span>`;
  const synced = x.consolidated_at && x.updated_at <= x.consolidated_at;
  return synced
    ? `<span class="status-pill status-active">${esc(_L('生效中 · 已归并入 L0/L1', 'Active · Consolidated'))}</span>`
    : `<span class="status-pill status-pending">${esc(_L('生效中 · 待归并入 L0/L1', 'Active · Pending Consolidation'))}</span>`;
}

function fill() {
  const x = current || {};
  let body = x.raw_memory || x.summary || '';
  try {
    const parsed = JSON.parse(body);
    if (parsed && typeof parsed === 'object' && ('rollout_summary' in parsed || 'promoted_from' in parsed)) {
      body = x.summary || parsed.rollout_summary || '';
    }
  } catch (e) {}
  const readonly = x.category === 'task_group';
  if ($('editor-title')) {
    $('editor-title').textContent = x.id
      ? (readonly ? _L('查看 L1 子章节（从属于 MEMORY.md）', 'View L1 Section (MEMORY.md)') : _L('编辑 L2 单篇文档', 'Edit L2 Document'))
      : _L('新建 L2 单篇文档', 'New L2 Document');
  }
  if ($('record-state')) $('record-state').innerHTML = renderRecordState(x);
  if ($('record-metadata')) {
    $('record-metadata').innerHTML = x.id ? `
      <span>ID: <code>${esc(x.id)}</code></span>
      ${x.recall_count > 0 ? `<span class="badge cat-preference">${esc(_L(`🔥 已召回 ${x.recall_count} 次`, `🔥 ${x.recall_count} recall(s)`))}</span>` : ''}
      ${x.transcript_path ? `<span>${esc(_L('原始会话日志：', 'Transcript: '))}<code>${esc(x.transcript_path)}</code></span>` : ''}
    ` : '';
    $('record-metadata').hidden = !x.id;
  }
  if (typeof renderEditorAttachControls === 'function') {
    renderEditorAttachControls(x);
  }
  if ($('readonly-banner')) $('readonly-banner').hidden = !readonly;
  ['title', 'edit-category', 'edit-applicability', 'edit-workspace', 'tags', 'body', 'save', 'delete'].forEach(id => {
    if ($(id)) $(id).disabled = readonly;
  });
  if ($('title')) $('title').value = x.title || '';
  if ($('edit-category')) $('edit-category').value = x.category || 'note';
  if ($('edit-applicability')) $('edit-applicability').value = x.id ? (x.applicability || 'unknown') : 'universal';
  if ($('edit-workspace')) $('edit-workspace').value = x.workspace || '';
  if ($('tags')) $('tags').value = (x.tags || []).join(', ');
  if ($('body')) $('body').value = body;
  if ($('source-file-label')) $('source-file-label').textContent = x.source_file ? `${_L('文件：', 'File: ')}${x.source_file}` : '';
  if ($('save')) $('save').textContent = x.id ? _L('保存修改', 'Save Changes') : _L('创建文档', 'Create Document');
  if ($('cancel-new')) $('cancel-new').hidden = Boolean(x.id) || (!lastSelectedId && !records.length);
  if ($('promote-runbook-btn')) {
    const canPromote = Boolean(x.id && x.is_active && ['rollout', 'troubleshooting', 'note'].includes(x.category));
    $('promote-runbook-btn').hidden = !canPromote;
  }
  if ($('archive')) {
    $('archive').hidden = !x.id;
    $('archive').textContent = x.is_active ? _L('归档停用', 'Archive') : _L('恢复启用', 'Restore');
  }
  if ($('delete')) $('delete').hidden = !x.id;
  updateCategoryHint();
}

function renderSearchItemCard(x) {
  const cat = catMeta(x.category).label;
  const src = agentLabel(x.source_agent);
  const preview = x.matched_snippet || x.summary || x.raw_memory || '';
  return `<div class="tree-child-wrap">
    <button class="item ${current && current.id === x.id ? 'selected' : ''}" data-id="${esc(x.id)}" type="button">
      <div class="item-top">
        <strong>${esc(x.title)}</strong>
        <span class="item-time">${esc(fmtDate(x.updated_at))}</span>
      </div>
      <p>${esc(preview)}</p>
      <div class="meta">
        <span class="badge cat-${esc(x.category)}">${esc(cat)}</span>
        ${renderScopeBadge(x.applicability, x.category)}
        ${x.recall_count > 0 ? `<span class="badge cat-preference">🔥 ${esc(x.recall_count)}</span>` : ''}
        <span>${esc(_L('来源：', 'Source: '))}${esc(src)}</span>
        ${x.source_file ? `<code class="item-path" title="${esc(x.source_file)}">${esc(x.source_file)}</code>` : ''}
        ${x.is_active ? '' : `<span>· ${esc(_L('已归档', 'Archived'))}</span>`}
      </div>
    </button>
  </div>`;
}

let memoriesLoadSeq = 0;
let detailLoadSeq = 0;

async function loadMemories(autoSelect = false) {
  const seq = ++memoriesLoadSeq;
  const p = new URLSearchParams();
  ['q', 'agent', 'category', 'workspace', 'status'].forEach(k => {
    const el = $(k);
    p.set(k === 'agent' ? 'source_agent' : k, el ? el.value : '');
  });
  const scopeVal = ($('scope-filter') && $('scope-filter').value) || '';
  if (scopeVal.startsWith('for:')) p.set('for_agent', scopeVal.slice(4));
  else if (scopeVal.startsWith('app:')) p.set('applicability', scopeVal.slice(4));
  const isCold = typeof coldOnlyFilter !== 'undefined' && Boolean(coldOnlyFilter);
  if (isCold) p.set('cold_only', '1');
  const r = await api('memories?' + p);
  if (seq !== memoriesLoadSeq) return;
  const tierVal = ($('tier-filter') && $('tier-filter').value) || '';
  records = (r.memories || []).filter(x => {
    if (tierVal === 'l1') return x.category === 'task_group';
    if (tierVal === 'l2') return x.category !== 'task_group';
    return true;
  });
  if ($('special-filter-bar')) {
    $('special-filter-bar').hidden = !isCold;
    if (isCold && $('special-filter-text')) {
      $('special-filter-text').textContent = _L(`当前正在审阅 30 天零召回冷档案（共 ${records.length} 篇）`, `Viewing 30-day zero-recall cold records (${records.length})`);
    }
  }
  if ($('count')) $('count').textContent = _L(`共 ${records.length} 条`, `${records.length} match(es)`);

  if (autoSelect && !isCreatingNew && !current && records.length) {
    current = records.find(x => x.category !== 'task_group') || records[0];
    lastSelectedId = current.id;
    fill();
  } else if (isCreatingNew && !current && $('cancel-new')) {
    $('cancel-new').hidden = !lastSelectedId && !records.length;
  }

  // Group search results strictly by Memory Hierarchy (L1 parent -> chapters vs L2 parent folders -> files)
  const l1Items = records.filter(x => x.category === 'task_group');
  const l2Notes = records.filter(x => ['note', 'preference', 'tip', 'troubleshooting'].includes(x.category));
  const l2Rollouts = records.filter(x => x.category === 'rollout');
  const l2Runbooks = records.filter(x => x.category === 'runbook');

  const groupsHtml = [];
  if (l2Notes.length) {
    groupsHtml.push(`<div>
      <div class="search-group-head"><span>${esc(_L('L2 · notes/ 目录文档', 'L2 · notes/ Documents'))}</span><span class="badge cat-troubleshooting">${l2Notes.length}</span></div>
      <div class="tree-branch">${l2Notes.map(renderSearchItemCard).join('')}</div>
    </div>`);
  }
  if (l2Rollouts.length) {
    groupsHtml.push(`<div>
      <div class="search-group-head"><span>${esc(_L('L2 · rollouts/ 会话复盘', 'L2 · rollouts/ Sessions'))}</span><span class="badge cat-rollout">${l2Rollouts.length}</span></div>
      <div class="tree-branch">${l2Rollouts.map(renderSearchItemCard).join('')}</div>
    </div>`);
  }
  if (l2Runbooks.length) {
    groupsHtml.push(`<div>
      <div class="search-group-head"><span>${esc(_L('L2 · runbooks/ 运维手册', 'L2 · runbooks/ Packages'))}</span><span class="badge cat-runbook">${l2Runbooks.length}</span></div>
      <div class="tree-branch">${l2Runbooks.map(renderSearchItemCard).join('')}</div>
    </div>`);
  }
  if (l1Items.length) {
    groupsHtml.push(`<div>
      <div class="search-group-head"><span>${esc(_L('L1 · MEMORY.md 主题章节', 'L1 · MEMORY.md Task Groups'))}</span><span class="badge cat-task_group">${l1Items.length}</span></div>
      <div class="tree-branch">${l1Items.map(renderSearchItemCard).join('')}</div>
    </div>`);
  }

  if ($('items')) {
    $('items').innerHTML = groupsHtml.length
      ? groupsHtml.join('')
      : `<div class="empty">${esc(_L('没有找到匹配的记忆条目', 'No matching memory records'))}<br><span style="font-size:12px">${esc(_L('可清空筛选条件，或点击右上角「＋ 新建 L2 记忆」', 'Clear filters or click "+ New L2 Memory" above'))}</span></div>`;
  }

  if (typeof document !== 'undefined' && typeof document.querySelectorAll === 'function') {
    document.querySelectorAll('.item').forEach(b => {
      b.onclick = () => selectRecord(b.dataset.id).catch(report);
    });
  }
}

async function selectRecord(id) {
  const seq = ++detailLoadSeq;
  memoriesLoadSeq++;
  isCreatingNew = false;
  const resp = await api('memories/' + encodeURIComponent(id));
  if (seq !== detailLoadSeq || isCreatingNew) return;
  current = resp.record;
  lastSelectedId = current.id;
  if (typeof ensureActiveGroupTitles === 'function' && !activeGroupTitles.length) {
    await ensureActiveGroupTitles();
  }
  fill();
  await loadMemories(false);
}

if ($('new')) $('new').onclick = () => startNewMemory('note');

if (HAS_DOM) {
  if ($('cancel-new')) {
    $('cancel-new').onclick = () => {
      isCreatingNew = false;
      const fallbackId = lastSelectedId || ((records.find(x => x.category !== 'task_group') || records[0] || {}).id);
      if (fallbackId) selectRecord(fallbackId).catch(report);
    };
  }

  if ($('clear-special-filter')) {
    $('clear-special-filter').onclick = () => {
      coldOnlyFilter = false;
      loadMemories(true).catch(report);
    };
  }

  if ($('attach-group-btn')) {
    $('attach-group-btn').onclick = () => {
      if (!current || !current.id || !$('attach-group-select')) return;
      attachRecordToGroup(current.id, $('attach-group-select').value);
    };
  }

  if ($('promote-runbook-btn')) {
    $('promote-runbook-btn').onclick = () => {
      if (!current || !current.id) return;
      triggerPromoteRunbookPreview([current.id], current.title || current.slug || current.id);
    };
  }

  if ($('reset-filters')) {
    $('reset-filters').onclick = () => {
      isCreatingNew = false;
      coldOnlyFilter = false;
      ['q', 'tier-filter', 'agent', 'scope-filter', 'category', 'workspace'].forEach(id => {
        if ($(id)) $(id).value = '';
      });
      if ($('status')) $('status').value = 'active';
      loadMemories(true).catch(report);
    };
  }

  if ($('save')) {
    $('save').onclick = async () => {
      try {
        const data = {
          title: $('title').value,
          category: $('edit-category').value,
          applicability: $('edit-applicability').value,
          workspace: $('edit-workspace').value,
          tags: $('tags').value.split(',').map(s => s.trim()).filter(Boolean),
          raw_memory: $('body').value,
          expected_version: current && current.version,
        };
        const isUpdate = Boolean(current && current.id);
        const r = await api('memories' + (isUpdate ? '/' + encodeURIComponent(current.id) : ''), isUpdate ? 'PUT' : 'POST', data);
        isCreatingNew = false;
        current = r.record;
        lastSelectedId = current.id;
        activeTier = 'l2';
        selectedTreeKey = 'rec:' + current.id;
        fill();
        await loadMemories(false);
        await refreshSidebarCounts();
        message(isUpdate ? _L('修改已保存至 L2 文件与搜索索引', 'Saved changes to L2 file and search index') : _L('新文档已创建并写入 L2 目录', 'Created new L2 document'));
      } catch (e) { report(e); }
    };
  }

  if ($('archive')) {
    $('archive').onclick = async () => {
      if (!current || !current.id) return;
      try {
        const nextActive = !current.is_active;
        current = (await api('memories/' + encodeURIComponent(current.id) + '/archive', 'POST', { active: nextActive })).record;
        fill();
        await loadMemories(false);
        await refreshSidebarCounts();
        message(nextActive ? _L('已恢复启用该条记忆', 'Record restored') : _L('已归档停用，默认不再参与检索', 'Record archived'));
      } catch (e) { report(e); }
    };
  }

  if ($('delete')) {
    $('delete').onclick = async () => {
      if (!current || !current.id || !confirm(_L('确定永久删除这篇 L2 文档吗？', 'Permanently delete this L2 document?'))) return;
      try {
        await api('memories/' + encodeURIComponent(current.id), 'DELETE');
        current = null;
        lastSelectedId = null;
        await loadMemories(true);
        fill();
        await refreshSidebarCounts();
        message(_L('文档已永久删除', 'Document permanently deleted'));
      } catch (e) { report(e); }
    };
  }

  let filterDebounce;
  ['q', 'tier-filter', 'agent', 'scope-filter', 'category', 'workspace', 'status'].forEach(id => {
    const el = $(id);
    if (!el) return;
    const ev = el.tagName === 'SELECT' ? 'change' : 'input';
    el.addEventListener(ev, () => {
      clearTimeout(filterDebounce);
      filterDebounce = setTimeout(() => loadMemories(false).catch(report), 160);
    });
  });
}

// ==================== 3. Core Rules (Multi-View + Inline Edit) ====================
let editingRuleKey = null; // e.g. 'tips:0'

if ($('toggle-rule-help')) {
  $('toggle-rule-help').onclick = () => {
    const box = $('rule-help-box');
    if (box) box.hidden = !box.hidden;
  };
}

function markRulesDirty(dirty) {
  const isReadonly = Boolean(currentRulesPayload && currentRulesPayload.readonly);
  rulesDirty = !isReadonly && Boolean(dirty);
  const vMeta = l0ViewMeta(activeRuleView);
  const hint = $('rules-dirty-hint');
  if (!hint) return;
  if (isReadonly) {
    hint.textContent = _L(`当前「${vMeta.label}」为只读合成预览（请切换到对应规则源编辑）`, `"${vMeta.label}" is a read-only compiled view (switch to a source tab to edit)`);
    hint.style.color = 'var(--muted)';
    return;
  }
  hint.textContent = rulesDirty
    ? _L(`● 「${vMeta.label}」有尚未保存的修改，请点击右侧按钮保存 (⌘S)`, `● Unsaved changes in "${vMeta.label}" — click Save (⌘S)`)
    : _L(`✓ 当前「${vMeta.label}」规则已保存并与磁盘一致`, `✓ "${vMeta.label}" rules saved and in sync with disk`);
  hint.style.color = rulesDirty ? 'var(--amber-ink)' : 'var(--ink)';
}

function formatRuleHierarchyHtml(blockText, originBadgeHtml = '') {
  const lines = String(blockText || '').split('\n');
  const mainLine = renderInlineMd(lines[0] || '');
  const subLines = lines.slice(1).filter(l => l.trim());
  const headHtml = originBadgeHtml
    ? `<div style="margin-bottom:3px">${originBadgeHtml}</div><div class="rule-item-main">${mainLine}</div>`
    : `<div class="rule-item-main">${mainLine}</div>`;
  if (!subLines.length) return headHtml;
  return `${headHtml}
    <div class="rule-sub-tree">
      ${subLines.map(l => `<div>${renderInlineMd(l.trim())}</div>`).join('')}
    </div>`;
}

function renderRuleCards(kind) {
  const textareaId = kind === 'tips' ? 'tips' : 'preferences';
  const listId = kind === 'tips' ? 'tips-list' : 'prefs-list';
  const badgeId = kind === 'tips' ? 'tips-count-badge' : 'prefs-count-badge';
  if (!$(textareaId) || !$(listId) || !$(badgeId)) return;
  const isReadonly = Boolean(currentRulesPayload && currentRulesPayload.readonly);
  const items = parseRuleTextarea($(textareaId).value);
  $(badgeId).textContent = _L(`${items.length} 条`, `${items.length}`);

  const specificList = kind === 'tips'
    ? (currentRulesPayload.specific_tips || [])
    : (currentRulesPayload.specific_preferences || []);
  const specificKeySet = new Set(specificList.map(normRuleKey));

  $(listId).innerHTML = items.length ? items.map((item, idx) => {
    const itemKey = `${kind}:${idx}`;
    if (!isReadonly && editingRuleKey === itemKey) {
      return `<div class="rule-item" style="border-color:var(--accent)">
        <div class="inline-rule-editor">
          <textarea data-inline-ta="${itemKey}">${esc(item)}</textarea>
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
            <span class="subtle">${esc(_L('支持多行（2 空格缩进作为下级子项）· ⌘+Enter 确认', 'Multi-line supported (indent 2 spaces for sub-bullets) · ⌘+Enter to save'))}</span>
            <div style="display:flex;gap:6px">
              <button class="btn sm" data-inline-cancel="${itemKey}" type="button">${esc(_L('取消', 'Cancel'))}</button>
              <button class="btn sm primary" data-inline-save="${itemKey}" type="button">${esc(_L('完成', 'Done'))}</button>
            </div>
          </div>
        </div>
      </div>`;
    }

    let originBadge = '';
    let jumpSourceView = '';
    if (activeRuleView === 'agy' || activeRuleView === 'codex') {
      const isSpecific = specificKeySet.has(normRuleKey(item));
      jumpSourceView = isSpecific ? `${activeRuleView}_only` : 'shared';
      originBadge = isSpecific
        ? (activeRuleView === 'agy'
            ? `<span class="badge scope-agy">${esc(_L('来源：AGY 专属源', 'Source: AGY Overlay'))}</span>`
            : `<span class="badge scope-codex">${esc(_L('来源：Codex 专属源', 'Source: Codex Overlay'))}</span>`)
        : `<span class="badge scope-universal">${esc(_L('来源：通用底座', 'Source: Shared Base'))}</span>`;
    } else if (activeRuleView === 'agy_only') {
      originBadge = `<span class="badge scope-agy">${esc(_L('AGY 专属', 'AGY Only'))}</span>`;
    } else if (activeRuleView === 'codex_only') {
      originBadge = `<span class="badge scope-codex">${esc(_L('Codex 专属', 'Codex Only'))}</span>`;
    }

    const actionHtml = isReadonly
      ? `<div class="rule-item-actions">
           <button class="btn ghost sm" data-rjump="${esc(jumpSourceView)}" type="button">${esc(_L('源视图 →', 'Source →'))}</button>
         </div>`
      : `<div class="rule-item-actions">
           <button class="btn ghost sm" data-redit="${itemKey}" type="button">${esc(_L('编辑', 'Edit'))}</button>
           <button class="btn ghost sm" style="color:var(--danger)" data-rdel="${itemKey}" type="button">${esc(_L('删除', 'Delete'))}</button>
         </div>`;

    return `
    <div class="rule-item">
      <div style="flex:1;min-width:0">${formatRuleHierarchyHtml(item, originBadge)}</div>
      ${actionHtml}
    </div>`;
  }).join('') : `<div class="empty" style="padding:24px 12px">${esc(isReadonly ? _L('当前合成视图暂无规则', 'No rules in this compiled view') : _L('暂无规则，可在下方输入框添加', 'No rules yet — add one below'))}</div>`;

  if (typeof $(listId).querySelectorAll === 'function') {
    $(listId).querySelectorAll('[data-rjump]').forEach(btn => {
      btn.onclick = () => {
        activeRuleView = btn.dataset.rjump || 'shared';
        loadRules().catch(report);
      };
    });

    if (!isReadonly) {
      $(listId).querySelectorAll('[data-rdel]').forEach(btn => {
        btn.onclick = () => {
          const [k, i] = btn.dataset.rdel.split(':');
          const tid = k === 'tips' ? 'tips' : 'preferences';
          const arr = parseRuleTextarea($(tid).value);
          arr.splice(Number(i), 1);
          $(tid).value = arr.join('\n');
          editingRuleKey = null;
          markRulesDirty(true);
          renderRuleCards(k);
        };
      });

      $(listId).querySelectorAll('[data-redit]').forEach(btn => {
        btn.onclick = () => {
          editingRuleKey = btn.dataset.redit;
          renderRuleCards('tips');
          renderRuleCards('prefs');
          const ta = HAS_DOM ? document.querySelector(`[data-inline-ta="${editingRuleKey}"]`) : null;
          if (ta) { ta.focus(); ta.setSelectionRange(ta.value.length, ta.value.length); }
        };
      });

      $(listId).querySelectorAll('[data-inline-cancel]').forEach(btn => {
        btn.onclick = () => {
          editingRuleKey = null;
          renderRuleCards(kind);
        };
      });

      const commitInline = key => {
        const [k, i] = key.split(':');
        const tid = k === 'tips' ? 'tips' : 'preferences';
        const ta = HAS_DOM ? document.querySelector(`[data-inline-ta="${key}"]`) : null;
        if (!ta) return;
        const arr = parseRuleTextarea($(tid).value);
        const val = ta.value.trim().replace(/^[-*+]\s+/, '');
        if (val) arr[Number(i)] = val;
        $(tid).value = arr.join('\n');
        editingRuleKey = null;
        markRulesDirty(true);
        renderRuleCards(k);
      };

      $(listId).querySelectorAll('[data-inline-save]').forEach(btn => {
        btn.onclick = () => commitInline(btn.dataset.inlineSave);
      });

      $(listId).querySelectorAll('[data-inline-ta]').forEach(ta => {
        ta.addEventListener('keydown', e => {
          if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
            e.preventDefault();
            commitInline(ta.dataset.inlineTa);
          } else if (e.key === 'Escape') {
            e.preventDefault();
            editingRuleKey = null;
            renderRuleCards(kind);
          }
        });
      });
    }
  }

  if (rulesLoadedOnce && activeRuleView === 'shared' && $('tips') && $('preferences') && $('nav-rule-count')) {
    const total = parseRuleTextarea($('tips').value).length + parseRuleTextarea($('preferences').value).length;
    $('nav-rule-count').textContent = String(total);
  }
}

function addRuleItem(kind) {
  const inputId = kind === 'tips' ? 'add-tip-input' : 'add-pref-input';
  const tid = kind === 'tips' ? 'tips' : 'preferences';
  if (!$(inputId) || !$(tid)) return;
  const val = $(inputId).value.trim().replace(/^[-*+]\s+/, '');
  if (!val) return;
  const arr = parseRuleTextarea($(tid).value);
  arr.push(val);
  $(tid).value = arr.join('\n');
  $(inputId).value = '';
  markRulesDirty(true);
  renderRuleCards(kind);
}

if (HAS_DOM) {
  if ($('add-tip-btn')) $('add-tip-btn').onclick = () => addRuleItem('tips');
  if ($('add-pref-btn')) $('add-pref-btn').onclick = () => addRuleItem('prefs');
  if ($('add-tip-input')) $('add-tip-input').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); addRuleItem('tips'); } });
  if ($('add-pref-input')) $('add-pref-input').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); addRuleItem('prefs'); } });
  ['tips', 'preferences'].forEach(id => {
    if ($(id)) {
      $(id).addEventListener('input', () => {
        markRulesDirty(true);
        renderRuleCards(id === 'tips' ? 'tips' : 'prefs');
      });
    }
  });

  if ($('toggle-rule-mode')) {
    $('toggle-rule-mode').onclick = () => {
      ruleRawMode = !ruleRawMode;
      editingRuleKey = null;
      $('tips-visual-pane').hidden = ruleRawMode;
      $('prefs-visual-pane').hidden = ruleRawMode;
      $('tips-raw-pane').hidden = !ruleRawMode;
      $('prefs-raw-pane').hidden = !ruleRawMode;
      $('toggle-rule-mode').textContent = ruleRawMode ? _L('切换为逐条卡片模式', 'Switch to Card View') : _L('切换为批量文本模式', 'Switch to Bulk Text');
      if (!ruleRawMode) {
        renderRuleCards('tips');
        renderRuleCards('prefs');
      }
    };
  }

  document.querySelectorAll('[data-rule-view]').forEach(btn => {
    btn.onclick = () => {
      const nextView = btn.dataset.ruleView;
      if (nextView === activeRuleView) return;
      if (rulesDirty && !confirm(_L('当前视图有未保存的规则修改，确定放弃修改并切换视图吗？', 'Discard unsaved rule edits and switch view?'))) return;
      editingRuleKey = null;
      activeRuleView = nextView;
      loadRules().catch(report);
    };
  });
}

function syncCodexRuleTag(info) {
  const details = (info && info.instruction_target_details) || ((info && info.instruction_targets) || []).map(t => ({ target: t, view: 'shared' }));
  const hasCodexSync = details.some(d => d.view === 'codex');
  const codexOnlyTag = HAS_DOM && typeof document.querySelector === 'function'
    ? document.querySelector('[data-rule-view="codex_only"] .view-seg-tag')
    : null;
  if (codexOnlyTag) codexOnlyTag.textContent = hasCodexSync ? _L('可编辑', 'Editable') : _L('仅本地预览', 'Local Only');
  return { details, hasCodexSync };
}

let rulesLoadSeq = 0;

async function loadRules() {
  const seq = ++rulesLoadSeq;
  const view = activeRuleView || 'shared';
  const vMeta = l0ViewMeta(view);
  if (HAS_DOM && typeof document.querySelectorAll === 'function') {
    document.querySelectorAll('[data-rule-view]').forEach(b => b.classList.toggle('active', b.dataset.ruleView === view));
  }
  if ($('rules-doc-path')) $('rules-doc-path').textContent = vMeta.file;
  if ($('rules-view-desc')) $('rules-view-desc').innerHTML = vMeta.ruleDesc;

  const [r, info, audit] = await Promise.all([
    api('rules?view=' + encodeURIComponent(view)),
    api('stats'),
    api('audit').catch(() => null),
  ]);
  if (seq !== rulesLoadSeq || view !== (activeRuleView || 'shared')) return;
  const { details, hasCodexSync } = syncCodexRuleTag(info);
  renderSyncBudgetStrip('rules-budget-strip', info);
  const ndStrip = $('rules-near-dup-strip');
  if (ndStrip) {
    const pairs = (audit && Array.isArray(audit.near_duplicate_l0_rules)) ? audit.near_duplicate_l0_rules : [];
    const ndHtml = buildNearDupHtml(pairs);
    ndStrip.hidden = !ndHtml;
    ndStrip.innerHTML = ndHtml;
    if (ndHtml) bindNearDupHandlers(ndStrip, pairs);
  }
  currentRulesPayload = r || { readonly: false, tips: [], preferences: [] };
  rulesLoadedOnce = true;
  const isReadonly = Boolean(currentRulesPayload.readonly);

  if ($('rules-doc-badge')) $('rules-doc-badge').textContent = isReadonly ? _L('只读合成预览', 'Read-Only Compiled') : _L('可编辑规则源', 'Editable Source');
  if ($('rules-doc-sub')) {
    $('rules-doc-sub').textContent = isReadonly
      ? _L('由通用底座与专属规则源编译生成', 'Compiled from Shared Base + client overlay')
      : _L('保存后自动重编译完整端视图', 'Saving automatically recompiles client views');
  }

  if ($('rules-readonly-banner')) {
    if (isReadonly) {
      const exclusiveKey = `${view}_only`;
      const exclusiveLabel = view === 'agy' ? _L('AGY 专属规则源', 'AGY Overlay') : _L('Codex 专属规则源', 'Codex Overlay');
      $('rules-readonly-banner').hidden = false;
      $('rules-readonly-banner').innerHTML = `
        <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap">
          <div>
            <strong>${esc(_L('合成端视图只读保护：', 'Compiled View Protection: '))}</strong>${esc(_L('为防止直接修改合成结果导致双端漂移，请按规则源编辑。', 'Edit rules in Shared Base or Client Overlay to keep compiled views drift-free.'))}
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <button class="btn sm primary" data-banner-jump="shared" type="button">${esc(_L('编辑通用底座', 'Edit Shared Base'))} (${(r.shared_tips || []).length + (r.shared_preferences || []).length})</button>
            <button class="btn sm" data-banner-jump="${esc(exclusiveKey)}" type="button">${esc(_L(`编辑 ${exclusiveLabel}`, `Edit ${exclusiveLabel}`))} (${(r.specific_tips || []).length + (r.specific_preferences || []).length})</button>
          </div>
        </div>`;
      if (typeof $('rules-readonly-banner').querySelectorAll === 'function') {
        $('rules-readonly-banner').querySelectorAll('[data-banner-jump]').forEach(btn => {
          btn.onclick = () => { activeRuleView = btn.dataset.bannerJump || 'shared'; loadRules().catch(report); };
        });
      }
    } else {
      $('rules-readonly-banner').hidden = true;
      $('rules-readonly-banner').innerHTML = '';
    }
  }

  if ($('tips-add-row')) $('tips-add-row').hidden = isReadonly;
  if ($('prefs-add-row')) $('prefs-add-row').hidden = isReadonly;
  if ($('tips')) $('tips').readOnly = isReadonly;
  if ($('preferences')) $('preferences').readOnly = isReadonly;
  if ($('save-rules')) {
    $('save-rules').disabled = isReadonly;
    $('save-rules').textContent = isReadonly
      ? _L('只读合成视图', 'Read-Only View')
      : (view === 'codex_only' && !hasCodexSync ? _L('保存本地 Codex 专属源', 'Save Local Codex Overlay') : _L('保存并同步目标', 'Save & Sync Targets'));
  }

  if ($('tips')) $('tips').value = (r.tips || []).join('\n');
  if ($('preferences')) $('preferences').value = (r.preferences || []).join('\n');
  markRulesDirty(false);
  renderRuleCards('tips');
  renderRuleCards('prefs');
  if ($('target-files-list')) {
    $('target-files-list').innerHTML = details.length
      ? details.map(d => {
          const tvLabel = l0ViewMeta(d.view).label || d.view;
          return `<span class="target-chip">${esc(d.target)} ← ${esc(tvLabel)}</span>`;
        }).join(' ')
      : `<span class="subtle">${esc(_L('暂未配置外部同步目标（仅更新本地摘要文件）', 'No external sync targets configured (local summaries only)'))}</span>`;
  }
}

if ($('save-rules')) {
  $('save-rules').onclick = async () => {
    if (currentRulesPayload && currentRulesPayload.readonly) return;
    try {
      if (editingRuleKey) {
        const [k, i] = editingRuleKey.split(':');
        const tid = k === 'tips' ? 'tips' : 'preferences';
        const ta = HAS_DOM ? document.querySelector(`[data-inline-ta="${editingRuleKey}"]`) : null;
        if (ta && $(tid)) {
          const arr = parseRuleTextarea($(tid).value);
          const val = ta.value.trim().replace(/^[-*+]\s+/, '');
          if (val) arr[Number(i)] = val;
          $(tid).value = arr.join('\n');
        }
        editingRuleKey = null;
      }
      rulesLoadSeq++;
      const view = activeRuleView || 'shared';
      const tips = parseRuleTextarea($('tips').value);
      const preferences = parseRuleTextarea($('preferences').value);
      const r = await api('rules', 'PUT', { tips, preferences, view, sync: true, expected_version: currentRulesPayload && currentRulesPayload.version });
      currentRulesPayload = r.rules || { readonly: false, tips, preferences };
      $('tips').value = (currentRulesPayload.tips || tips).join('\n');
      $('preferences').value = (currentRulesPayload.preferences || preferences).join('\n');
      editingRuleKey = null;
      markRulesDirty(false);
      renderRuleCards('tips');
      renderRuleCards('prefs');
      await refreshSidebarCounts();
      const info = await api('stats').catch(() => null);
      if (info) renderSyncBudgetStrip('rules-budget-strip', info);
      const vMeta = l0ViewMeta(view);
      message(formatSyncFeedback(r.synced_targets, _L(`「${vMeta.label}」已保存`, `Saved "${vMeta.label}"`)));
    } catch (e) { report(e); }
  };
}

// ==================== 4. Privacy & Ingest ====================
function isSessionFailed(x) {
  return !x.ignored && (x.last_result === 'failed' || Number(x.scan_failure_count || 0) > 0);
}

function renderSessionsList() {
  const sessionsEl = $('sessions');
  if (!sessionsEl) return;
  const failedTotal = allSessions.filter(isSessionFailed).length;
  if ($('session-tab-failed')) {
    $('session-tab-failed').textContent = failedTotal > 0
      ? _L(`失败退避 (${failedTotal})`, `Failed / Backoff (${failedTotal})`)
      : _L('失败退避', 'Failed / Backoff');
  }

  const filtered = allSessions.filter(x => {
    const isIgnored = Boolean(x.ignored);
    const isFailed = isSessionFailed(x);
    const isSkipped = !isIgnored && !isFailed && Boolean(x.skip_reason);
    if (sessionFilter === 'failed') return isFailed;
    if (sessionFilter === 'ignored') return isIgnored;
    if (sessionFilter === 'skipped') return isSkipped;
    if (sessionFilter === 'normal') return !isIgnored && !isSkipped && !isFailed;
    return true;
  });

  if (!filtered.length) {
    sessionsEl.innerHTML = `<div class="empty">${esc(_L('当前筛选条件下暂无对话记录', 'No sessions match this filter'))}</div>`;
    return;
  }

  const byHost = {};
  filtered.forEach(x => {
    const host = x.source_agent || 'other';
    (byHost[host] = byHost[host] || []).push(x);
  });

  sessionsEl.innerHTML = Object.entries(byHost).map(([host, items]) => {
    const hostTitle = _L(`${agentLabel(host)} 会话`, `${agentLabel(host)} Sessions`);
    const rows = items.map(x => {
      const key = x.session_key || x.id || '';
      const isIgnored = Boolean(x.ignored);
      const isFailed = isSessionFailed(x);
      const isSkipped = !isIgnored && !isFailed && Boolean(x.skip_reason);
      const rawReason = x.ignore_reason || x.reason || x.skip_reason || x.last_result || '';
      const reasonText = reasonLabel(rawReason);
      const failCount = Number(x.scan_failure_count || 0);
      const retryTs = x.scan_retry_after ? fmtDate(x.scan_retry_after) : '';

      let pill = `<span class="status-pill status-active">${esc(_L('采集中', 'Tracking'))}</span>`;
      let actionBtn = `<button class="btn sm" data-set-ignore="${esc(key)}" data-val="1" type="button">${esc(_L('排除此对话', 'Exclude'))}</button>`;
      if (isIgnored) {
        pill = `<span class="status-pill status-pending">${esc(_L('已排除', 'Excluded'))}</span>`;
        actionBtn = `<button class="btn sm" data-unignore="${esc(key)}" data-set-ignore="${esc(key)}" data-val="0" type="button">${esc(_L('恢复采集', 'Restore'))}</button>`;
      } else if (isFailed) {
        pill = `<span class="status-pill status-error">${esc(_L(`失败退避${failCount > 1 ? ` · ${failCount}次` : ''}`, `Backoff${failCount > 1 ? ` · ${failCount}x` : ''}`))}</span>`;
      } else if (isSkipped) {
        pill = `<span class="status-pill status-archived">${esc(_L('自动跳过', 'Skipped'))}</span>`;
        actionBtn = '';
      }

      const errNote = (isFailed && x.last_error)
        ? `<div class="session-err-note">${esc(String(x.last_error).slice(0, 220))}</div>`
        : '';

      return `<div class="tree-child-wrap">
        <div class="session-row">
          <div style="display:grid;gap:3px;min-width:0">
            <div class="session-id">${esc(key)}</div>
            <div class="meta">
              ${pill}
              ${reasonText ? `<span>${esc(reasonText)}</span>` : ''}
              ${isFailed && retryTs ? `<span>· ${esc(_L('下次重试：', 'Next retry: '))}<code>${esc(retryTs)}</code></span>` : ''}
              ${x.workspace ? `<span>· <code>${esc(x.workspace)}</code></span>` : ''}
            </div>
            ${errNote}
          </div>
          <div>${actionBtn}</div>
        </div>
      </div>`;
    }).join('');

    return `<div class="host-session-group">
      <div class="search-group-head">
        <span>${esc(hostTitle)}</span>
        <span class="badge cat-rollout">${items.length}</span>
      </div>
      <div class="tree-branch">${rows}</div>
    </div>`;
  }).join('');

  if (typeof sessionsEl.querySelectorAll === 'function') {
    sessionsEl.querySelectorAll('[data-set-ignore]').forEach(b => {
      b.onclick = async () => {
        const ignored = b.dataset.val === '1';
        try {
          const res = await api('sessions/ignore', 'POST', { session_key: b.dataset.setIgnore, ignored });
          await loadPrivacy();
          await refreshSidebarCounts();
          if (ignored) {
            message(res && res.purge_deferred
              ? _L('已将该对话加入隐私排除（归并占用中，未归并草稿将在下次归并前自动清理）', 'Excluded session (consolidation busy; drafts will be purged before next consolidation)')
              : _L('已将该对话加入隐私排除（未归并草稿已清理）', 'Excluded session and purged uncommitted drafts'));
          } else {
            message(_L('已恢复该对话后续新消息的采集', 'Restored session ingestion for future turns'));
          }
        } catch (e) { report(e); }
      };
    });
  }
}

if (HAS_DOM) {
  document.querySelectorAll('[data-sfilter]').forEach(tab => {
    tab.onclick = () => {
      sessionFilter = tab.dataset.sfilter;
      document.querySelectorAll('[data-sfilter]').forEach(x => x.classList.toggle('active', x === tab));
      renderSessionsList();
    };
  });
}

function pad2(n) { return String(Number(n) || 0).padStart(2, '0'); }
function hourPeriodLabel(h) {
  if (h < 5) return '凌晨';
  if (h < 8) return '清晨';
  if (h < 12) return '上午';
  if (h < 14) return '中午';
  if (h < 18) return '下午';
  if (h < 22) return '晚上';
  return '夜间';
}

function populateScheduleTimeSelects() {
  const isZh = _getLang() === 'zh';
  if ($('sched-cons-hour')) {
    const prev = $('sched-cons-hour').value;
    $('sched-cons-hour').innerHTML = Array.from({ length: 24 }, (_, h) =>
      isZh
        ? `<option value="${h}">${pad2(h)} 时 (${hourPeriodLabel(h)})</option>`
        : `<option value="${h}">${pad2(h)}:00</option>`
    ).join('');
    if (prev !== '') $('sched-cons-hour').value = prev;
  }
  if ($('sched-cons-minute')) {
    const prev = $('sched-cons-minute').value;
    $('sched-cons-minute').innerHTML = Array.from({ length: 60 }, (_, m) =>
      isZh
        ? `<option value="${m}">${pad2(m)} 分</option>`
        : `<option value="${m}">${pad2(m)} min</option>`
    ).join('');
    if (prev !== '') $('sched-cons-minute').value = prev;
  }
}
populateScheduleTimeSelects();

let savedScheduleSnapshot = { scan_interval_minutes: 30, idle_minutes: 120, consolidate_hour: 4, consolidate_minute: 0, language: 'auto' };
let lastSchedulePayload = null;
let lastPrivacyStats = null;
let lastAuditPayload = null;
let lastRunsPayload = null;
let lastTelemetryPayload = null;

function syncScheduleChipHighlights() {
  if (!HAS_DOM || !$('sched-scan-min') || !$('sched-idle-min') || !$('sched-cons-hour') || !$('sched-cons-minute')) return;
  const scanVal = String($('sched-scan-min').value);
  const idleVal = String($('sched-idle-min').value);
  const timeVal = `${pad2($('sched-cons-hour').value)}:${pad2($('sched-cons-minute').value)}`;
  document.querySelectorAll('[data-scan-preset]').forEach(b => b.classList.toggle('active', b.dataset.scanPreset === scanVal));
  document.querySelectorAll('[data-idle-preset]').forEach(b => b.classList.toggle('active', b.dataset.idlePreset === idleVal));
  document.querySelectorAll('[data-cons-preset]').forEach(b => b.classList.toggle('active', b.dataset.consPreset === timeVal));
}

function formatDurationText(mins) {
  const m = Number(mins) || 0;
  if (_getLang() === 'zh') {
    return (m >= 60 && m % 60 === 0) ? `${m / 60} 小时` : `${m} 分钟`;
  }
  if (m >= 60 && m % 60 === 0) {
    const h = m / 60;
    return `${h} hr${h === 1 ? '' : 's'}`;
  }
  return `${m} min`;
}

function formatMemoryLangLabel(lang) {
  if (lang === 'en') return _L('英文 (English)', 'English');
  if (lang === 'zh') return _L('简体中文', 'Simplified Chinese');
  return _L('自动语言', 'Auto');
}

function updateScheduleSummaryBanner(dirty = false) {
  if (!$('sched-dirty-hint') || !$('sched-scan-min') || !$('sched-idle-min') || !$('sched-cons-hour') || !$('sched-cons-minute')) return;
  const scanMin = Number($('sched-scan-min').value) || 30;
  const idleMin = Number($('sched-idle-min').value) || 120;
  const hh = pad2($('sched-cons-hour').value);
  const mm = pad2($('sched-cons-minute').value);
  const memLang = ($('sched-language') && $('sched-language').value) || (savedScheduleSnapshot.language || 'auto');
  const summary = _L(
    `每 ${formatDurationText(scanMin)}巡检（静默满 ${formatDurationText(idleMin)}提取） · 每日 ${hh}:${mm} 归并 · 语言：${formatMemoryLangLabel(memLang)}`,
    `Scan every ${formatDurationText(scanMin)} (idle ${formatDurationText(idleMin)}) · Daily ${hh}:${mm} · Lang: ${formatMemoryLangLabel(memLang)}`
  );
  if (dirty) {
    $('sched-dirty-hint').textContent = _L(`● 待保存修改：${summary}`, `● Unsaved changes: ${summary}`);
    $('sched-dirty-hint').style.color = 'var(--amber-ink)';
  } else {
    $('sched-dirty-hint').textContent = _L(`✓ 当前生效策略：${summary}`, `✓ Active policy: ${summary}`);
    $('sched-dirty-hint').style.color = 'var(--ink)';
  }
  syncScheduleChipHighlights();
}

function applyDynamicScheduleLabels(sched) {
  if (!sched) return;
  const scanTxt = formatDurationText(sched.scan_interval_minutes);
  const idleTxt = formatDurationText(sched.idle_minutes);
  const timeTxt = `${pad2(sched.consolidate_hour)}:${pad2(sched.consolidate_minute)}`;
  if ($('op-scan-desc')) {
    $('op-scan-desc').textContent = _L(
      `检查静默满 ${idleTxt} 的对话并提炼为 L2 档案（每 ${scanTxt} 自动运行）。`,
      `Extract conversations idle for ${idleTxt} into L2 records (auto-runs every ${scanTxt}).`
    );
  }
  if ($('op-consolidate-desc')) {
    $('op-consolidate-desc').innerHTML = _L(
      `不等每日 ${esc(timeTxt)}，立即将待归并 L2 变更汇总进 <code>MEMORY.md</code> 与 L0。`,
      `Distill pending L2 changes into <code>MEMORY.md</code> and L0 now (scheduled daily at ${esc(timeTxt)}).`
    );
  }
}

function renderScheduleCard(schedPayload) {
  lastSchedulePayload = schedPayload || lastSchedulePayload;
  const sc = (schedPayload && schedPayload.schedule) || savedScheduleSnapshot;
  const ld = (schedPayload && schedPayload.launchd) || {};
  savedScheduleSnapshot = sc;
  populateScheduleTimeSelects();
  if ($('sched-scan-min')) $('sched-scan-min').value = sc.scan_interval_minutes ?? 30;
  if ($('sched-idle-min')) $('sched-idle-min').value = sc.idle_minutes ?? 120;
  if ($('sched-cons-hour')) $('sched-cons-hour').value = sc.consolidate_hour ?? 4;
  if ($('sched-cons-minute')) $('sched-cons-minute').value = sc.consolidate_minute ?? 0;
  if ($('sched-language')) $('sched-language').value = sc.language || 'auto';

  if ($('sched-launchd-pill') && $('sched-sub-hint')) {
    if (ld.managed && ld.scan_loaded && ld.consolidate_loaded) {
      $('sched-launchd-pill').innerHTML = `<span class="status-pill status-active">${esc(_L('● launchd 运行中', '● launchd Active'))}</span>`;
      $('sched-sub-hint').textContent = _L('修改保存后同步更新 config.json 与 ~/Library/LaunchAgents/*.plist。', 'Saving updates config.json and hot-reloads ~/Library/LaunchAgents/*.plist.');
    } else if (ld.managed) {
      $('sched-launchd-pill').innerHTML = `<span class="status-pill status-pending">${esc(_L('● launchd 已就绪（保存可重载）', '● launchd Ready (Save to Reload)'))}</span>`;
      $('sched-sub-hint').textContent = _L('点击保存将重新加载 LaunchAgents 定时任务。', 'Click Save to reload LaunchAgents jobs.');
    } else {
      $('sched-launchd-pill').innerHTML = `<span class="status-pill status-readonly">${esc(_L('仅写入 config.json', 'config.json Only'))}</span>`;
      $('sched-sub-hint').textContent = _L('当前目录未挂载 launchd；保存后写入 config.json。', 'launchd is not attached to this home; saving writes config.json only.');
    }
  }
  updateScheduleSummaryBanner(false);
  applyDynamicScheduleLabels(sc);
}

if (HAS_DOM) {
  ['sched-scan-min', 'sched-idle-min', 'sched-cons-hour', 'sched-cons-minute', 'sched-language'].forEach(id => {
    const el = $(id);
    if (!el) return;
    const ev = el.tagName === 'SELECT' ? 'change' : 'input';
    el.addEventListener(ev, () => updateScheduleSummaryBanner(true));
  });

  document.querySelectorAll('[data-scan-preset]').forEach(btn => {
    btn.onclick = () => { $('sched-scan-min').value = btn.dataset.scanPreset; updateScheduleSummaryBanner(true); };
  });
  document.querySelectorAll('[data-idle-preset]').forEach(btn => {
    btn.onclick = () => { $('sched-idle-min').value = btn.dataset.idlePreset; updateScheduleSummaryBanner(true); };
  });
  document.querySelectorAll('[data-cons-preset]').forEach(btn => {
    btn.onclick = () => {
      const [hh, mm] = btn.dataset.consPreset.split(':');
      $('sched-cons-hour').value = String(Number(hh));
      $('sched-cons-minute').value = String(Number(mm));
      updateScheduleSummaryBanner(true);
    };
  });

  if ($('save-schedule')) {
    $('save-schedule').onclick = async () => {
      const btn = $('save-schedule');
      const oldText = btn.textContent;
      btn.disabled = true;
      btn.textContent = _L('正在保存…', 'Saving…');
      try {
        const payload = {
          scan_interval_minutes: Number($('sched-scan-min').value),
          idle_minutes: Number($('sched-idle-min').value),
          consolidate_hour: Number($('sched-cons-hour').value),
          consolidate_minute: Number($('sched-cons-minute').value),
          language: ($('sched-language') && $('sched-language').value) || 'auto',
        };
        const r = await api('schedule', 'PUT', payload);
        renderScheduleCard(r);
        const ld = r.launchd || {};
        if (ld.errors && ld.errors.length) {
          message(_L('已写入 config.json，launchd 重载告警：', 'Saved config.json with launchd warnings: ') + ld.errors.join('; '));
        } else if (ld.managed) {
          message(_L('定时策略已保存并热重载 launchd', 'Schedule saved and launchd hot-reloaded'));
        } else {
          message(_L('定时策略已保存至 config.json', 'Schedule saved to config.json'));
        }
      } catch (e) { report(e); }
      finally { btn.disabled = false; btn.textContent = _L('保存并更新调度', 'Save & Reload Schedule'); }
    };
  }
}

function renderPrivacyMetrics(st, consTime, ignoredCount) {
  if (!$('metrics')) return;
  const cards = [
    { label: _L('生效中记忆 (L1+L2)', 'Active Memories (L1+L2)'), val: st.active_count ?? 0, desc: _L('当前参与检索与召回的有效记录', 'Records active in search and recall') },
    { label: _L(`待 ${consTime} 归并`, `Pending (${consTime})`), val: st.dirty_count ?? 0, desc: _L('新建或修改后待浓缩进主手册的条目', 'New/edited L2 records awaiting consolidation') },
    { label: _L('已归档历史', 'Archived'), val: st.archived_count ?? 0, desc: _L('已停用或被新规则替代的旧记录', 'Superseded or archived records') },
    { label: _L('已排除会话', 'Excluded Sessions'), val: ignoredCount, desc: _L('带 #nomem 或手动禁止采集的对话', 'Sessions with #nomem or manual opt-out') },
  ];
  $('metrics').innerHTML = cards.map(c => `
    <div class="card metric">
      <span class="metric-label">${esc(c.label)}</span>
      <strong>${esc(c.val)}</strong>
      <span class="metric-desc">${esc(c.desc)}</span>
    </div>
  `).join('');
}

let privacyLoadSeq = 0;

async function loadPrivacy(opts = {}) {
  const seq = ++privacyLoadSeq;
  const groupsPromise = !activeGroupTitles.length ? ensureActiveGroupTitles().catch(() => {}) : Promise.resolve();
  const [info, s, sched, audit, prov] = await Promise.all([api('stats'), api('sessions'), api('schedule'), api('audit'), api('providers'), groupsPromise]);
  if (seq !== privacyLoadSeq) return;
  const st = info.stats || {};
  lastPrivacyStats = info;
  lastAuditPayload = audit;
  lastRunsPayload = info.last_runs;
  lastTelemetryPayload = info.telemetry;
  lastProvidersPayload = prov;
  allSessions = s.sessions || [];
  const ignoredCount = allSessions.filter(x => x.ignored).length;
  renderSyncBudgetStrip('privacy-budget-strip', info);
  renderLastRunsStrip(info.last_runs);
  renderTelemetryStrip(info.telemetry);
  renderScheduleCard(sched);
  renderProvidersCard(prov);
  renderAuditCard(audit, st);
  if (info.actions && !opts.skipActionSync) {
    await applyServerActions(info.actions);
  } else {
    syncActionButtonsDom();
  }
  const consTime = sched && sched.schedule
    ? `${pad2(sched.schedule.consolidate_hour)}:${pad2(sched.schedule.consolidate_minute)}`
    : '04:00';
  renderPrivacyMetrics(st, consTime, ignoredCount);
  renderSessionsList();
}

function triggerCompactGroupPreview(groupTitle) {
  openPreviewDrawer({
    kind: 'compact-group',
    title: _L(`单章受控压缩 / 拆分预览 · ${groupTitle}`, `Compact / Split Group Preview · ${groupTitle}`),
    sub: _L('仅重整目标超载章节，其余 L1 章节原位字节冻结，保留 100% 活跃 L2 引用链', 'Compacts or splits only this group while keeping all other L1 sections byte-frozen and preserving 100% of active L2 links'),
    fetchFn: () => api('actions/compact-group', 'POST', { group_title: groupTitle, dry_run: true }),
    applyFn: async () => {
      const res = await api('actions/compact-group', 'POST', { group_title: groupTitle, dry_run: false });
      if ($('privacy') && !$('privacy').hidden) await loadPrivacy({ skipActionSync: true });
      await loadTree();
      await refreshSidebarCounts({ skipActionSync: true });
      const reps = Array.isArray(res.replacement_groups) && res.replacement_groups.length
        ? ` → ${res.replacement_groups.join(' / ')}`
        : '';
      message(_L(`已完成章节压缩/拆分${reps}`, `Group compacted/split${reps}`));
    },
  });
}

function triggerConsolidatePreview() {
  openPreviewDrawer({
    kind: 'consolidate-preview',
    title: _L('归并模拟预览 (consolidate --dry-run)', 'Consolidation Dry-Run Preview'),
    sub: _L('零写盘执行 Stage-2 归并与守恒门禁预检，确认差异后再落盘', 'Runs Stage-2 consolidation and safety gates with zero disk writes'),
    fetchFn: () => api('actions/consolidate-preview', 'POST', {}),
    applyFn: async () => {
      await runAction('consolidate');
    },
  });
}

function triggerPromoteRunbookPreview(recordIds, label) {
  openPreviewDrawer({
    kind: 'promote-runbook',
    title: _L(`提炼为运维手册预览 · ${label || recordIds[0]}`, `Runbook Promotion Preview · ${label || recordIds[0]}`),
    sub: _L('调用 Stage-2 将高频复盘/排障记录浓缩为标准 runbooks/<slug>/SKILL.md（零写盘预览）', 'Uses Stage-2 to distill high-recall records into runbooks/<slug>/SKILL.md (dry-run)'),
    fetchFn: () => api('actions/promote-runbook', 'POST', { record_ids: recordIds, dry_run: true }),
    applyFn: async (previewData) => {
      const res = await api('actions/promote-runbook', 'POST', {
        record_ids: recordIds,
        slug: (previewData && previewData.slug) || '',
        title: (previewData && previewData.title) || '',
        dry_run: false,
      });
      if ($('privacy') && !$('privacy').hidden) await loadPrivacy({ skipActionSync: true });
      await loadTree();
      await refreshSidebarCounts({ skipActionSync: true });
      const rec = res.record || {};
      message(_L(`已生成运维手册：${rec.source_file || rec.slug || 'SKILL.md'}`, `Created runbook: ${rec.source_file || rec.slug || 'SKILL.md'}`));
    },
  });
}

function renderAuditToolResult(kind, data) {
  const box = $('audit-tool-result');
  if (!box) return;
  box.hidden = false;
  if (kind === 'eval-search') {
    const r1 = ((Number(data.recall_at_1) || 0) * 100).toFixed(1);
    const rk = ((Number(data.recall_at_k) || 0) * 100).toFixed(1);
    const mrr = (Number(data.mrr) || 0).toFixed(3);
    const misses = Array.isArray(data.misses) ? data.misses : [];
    const missHtml = misses.length
      ? `<details style="font-size:11.5px"><summary style="cursor:pointer;color:var(--ink-secondary)">${esc(_L(`展开未命中 Top-${data.top_k} 样本 (${misses.length})`, `Show Top-${data.top_k} misses (${misses.length})`))}</summary><ul style="margin:5px 0 0 18px;padding:0;line-height:1.55">${misses.slice(0, 8).map(m => `<li>${esc(_L('查询 ', 'Query '))}<code>${esc(m.query)}</code> → ${esc(_L('期望：', 'expected: '))}${esc(m.source_title || (m.expected_slugs || []).join(', '))}</li>`).join('')}</ul></details>`
      : `<div class="subtle">${esc(_L(`✓ 全部抽样查询均命中 Top-${data.top_k}`, `✓ All sampled queries hit Top-${data.top_k}`))}</div>`;
    box.innerHTML = `<div class="audit-tool-head">
      <strong>${esc(_L(`检索召回自检结果（零模型 · ${data.query_count} 条抽样查询）`, `Search Recall Check (Zero LLM · ${data.query_count} sampled queries)`))}</strong>
      <button class="btn ghost sm" type="button" data-close-tool-res="1">${esc(_L('收起', 'Close'))}</button>
    </div>
    <div class="telemetry-metrics">
      <span>Recall@1: <strong>${esc(r1)}%</strong></span>
      <span>Recall@${esc(data.top_k)}: <strong>${esc(rk)}%</strong></span>
      <span>MRR: <strong>${esc(mrr)}</strong></span>
      <span>P50: <strong>${esc(data.p50_ms)}ms</strong></span>
      <span>P95: <strong>${esc(data.p95_ms)}ms</strong></span>
    </div>
    ${missHtml}`;
  } else if (kind === 'audit-purge') {
    const pn = data.purge_noise || {};
    const ps = data.prune_state || {};
    const ac = data.archive_cold || {};
    const isDry = Boolean(data.dry_run);
    const noiseN = Number(pn.archived_noise_count || 0);
    const tsN = Number(pn.calibrated_timestamp_count || 0);
    const sumN = Number(pn.cleaned_summary_count || 0);
    const stateN = Number(ps.removed_count ?? ps.pruned_missing_count ?? 0);
    const coldN = Number(ac.archived_count || 0);
    const hasChanges = (noiseN + tsN + sumN + stateN + coldN) > 0;
    box.innerHTML = `<div class="audit-tool-head">
      <strong>${esc(isDry ? _L('净化 / 会话裁剪 / 冷档案归档预览（未写盘）', 'Purge / Prune / Cold Archive Preview (Dry-Run)') : _L('✓ 已完成治理执行', '✓ Governance cleanup completed'))}</strong>
      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
        ${isDry && hasChanges ? `<button class="btn primary sm" type="button" data-apply-purge="1">${esc(_L('确认执行净化与裁剪', 'Confirm Cleanup'))}</button>` : ''}
        <button class="btn ghost sm" type="button" data-close-tool-res="1">${esc(_L('收起', 'Close'))}</button>
      </div>
    </div>
    <div class="telemetry-metrics">
      <span>${esc(_L('测试噪声归档：', 'Noise archived: '))}<strong>${esc(noiseN)}</strong></span>
      <span>${esc(_L('时间戳校准：', 'Timestamps calibrated: '))}<strong>${esc(tsN)}</strong></span>
      <span>${esc(_L('残留摘要清洗：', 'Summaries cleaned: '))}<strong>${esc(sumN)}</strong></span>
      <span>${esc(_L('缺失跳过会话清理：', 'Stale skipped sessions pruned: '))}<strong>${esc(stateN)}</strong>${esc(_L('（保留全部 ignored）', ' (all ignored kept)'))}</span>
      <span>${esc(_L('超 90 天游离冷档案：', '>90d unlinked cold records: '))}<strong>${esc(coldN)}</strong></span>
    </div>`;
    const applyBtn = box.querySelector('[data-apply-purge]');
    if (applyBtn) {
      applyBtn.onclick = async () => {
        applyBtn.disabled = true;
        applyBtn.textContent = _L('执行中…', 'Running…');
        try {
          const applied = await api('actions/audit-purge', 'POST', {
            purge_noise: true,
            prune_state: true,
            archive_cold: true,
            cold_days: 90,
            dry_run: false,
          });
          renderAuditToolResult('audit-purge', applied);
          await loadPrivacy({ skipActionSync: true });
          await refreshSidebarCounts({ skipActionSync: true });
          message(_L('已完成噪声净化、状态裁剪与游离冷档案归档', 'Completed noise cleanup, state pruning, and cold archive'));
        } catch (e) {
          applyBtn.disabled = false;
          applyBtn.textContent = _L('确认执行净化与裁剪', 'Confirm Cleanup');
          report(e);
        }
      };
    }
  }
  const closeBtn = box.querySelector('[data-close-tool-res]');
  if (closeBtn) closeBtn.onclick = () => { box.hidden = true; box.innerHTML = ''; };
}

function renderAuditCard(audit, st) {
  if (!audit || !$('audit-summary-body')) return;
  const dangling = (audit.dangling_l0_groups || []).length + (audit.dangling_l0_files || []).length + (audit.dangling_l1_refs || []).length;
  const attachable = audit.attachable_orphan_count ?? 0;
  const unscopedAttachable = audit.attachable_unscoped_count ?? 0;
  const orphans = audit.orphan_project_count ?? 0;
  const searchOnly = audit.search_only_orphan_count ?? (orphans - attachable + (audit.unscoped_unlinked_count ?? 0));
  const bloatedList = Array.isArray(audit.bloated_groups) ? audit.bloated_groups : [];
  const bloated = bloatedList.length;
  const coldCount = st.cold_l2_count ?? audit.cold_l2_count ?? 0;
  const nearDups = Array.isArray(audit.near_duplicate_l0_rules) ? audit.near_duplicate_l0_rules : [];

  if ($('audit-unscoped-wrap')) {
    $('audit-unscoped-wrap').hidden = unscopedAttachable <= 0;
    if ($('audit-unscoped-label')) {
      $('audit-unscoped-label').textContent = _L(`含高置信无工作区孤岛 (${unscopedAttachable})`, `Include high-confidence unscoped orphans (${unscopedAttachable})`);
    }
  }

  const fixBtn = $('audit-fix-btn');
  const includeUnscoped = Boolean($('audit-include-unscoped') && $('audit-include-unscoped').checked);
  const canFix = ((audit.dangling_l1_refs || []).length > 0) || attachable > 0 || (includeUnscoped && unscopedAttachable > 0);
  if (fixBtn) fixBtn.hidden = !canFix;

  if ($('audit-health-pill')) {
    $('audit-health-pill').innerHTML = audit.healthy
      ? `<span class="status-pill status-active">${esc(_L('✓ 引用完整', '✓ Healthy'))}</span>`
      : `<span class="status-pill status-pending">${esc(_L(`${dangling} 断链 · ${attachable} 待挂载`, `${dangling} dangling · ${attachable} attachable`))}</span>`;
  }

  const hotUnlinked = Array.isArray(audit.hot_unlinked) ? audit.hot_unlinked : [];
  const hotRunbooks = Array.isArray(audit.hot_runbook_candidates)
    ? audit.hot_runbook_candidates
    : (audit.hot_unpromoted || []);
  const topList = (audit.top_recalled || []).slice(0, 5).map(item =>
    `<button class="quick-chip" type="button" data-jump-hot="${esc(item.id)}" title="${esc(item.source_file || item.slug)}">${esc(item.title)} (${esc(item.recall_count)})</button>`
  ).join('');

  const issueLines = [];
  (audit.dangling_l1_refs || []).slice(0, 4).forEach(d => {
    issueLines.push(`<li>${esc(_L('L1 断链', 'L1 dangling'))} [<code>${esc(d.group)}</code>]: ${esc(d.ref)} (${esc(d.reason)})</li>`);
  });

  const bloatedBoxHtml = bloatedList.length ? `<div class="audit-subbox" style="margin-bottom:8px">
    <div class="audit-subbox-head">
      <span>${esc(_L(`超长 L1 章节治理 (>4,000 字 · ${bloated})`, `Overloaded L1 Groups (>4,000 chars · ${bloated})`))}</span>
      <span class="subtle">${esc(_L('使用 --compact-group 定向提纯或拆分子章，不波及其他章节', 'Targeted compaction/splitting via --compact-group without touching other groups'))}</span>
    </div>
    ${bloatedList.map(b => `<div class="bloated-row">
      <div style="min-width:0;flex:1 1 240px">
        <strong><code># Task Group: ${esc(b.title)}</code></strong>
        <span class="subtle"> · ${esc(_L(`${b.narrative_chars} 字 · ${b.linked_l2_count} 篇 L2`, `${b.narrative_chars} chars · ${b.linked_l2_count} L2`))}</span>
      </div>
      <button class="btn sm" type="button" data-compact-group="${esc(b.title)}">${esc(_L('预览压缩 / 拆分', 'Preview Compact / Split'))}</button>
    </div>`).join('')}
  </div>` : '';

  const nearDupBoxHtml = nearDups.length ? `<div style="margin-bottom:8px">${buildNearDupHtml(nearDups)}</div>` : '';

  const orphanList = (audit.orphan_records || []).slice(0, 8);
  const orphanBoxHtml = (orphanList.length && activeGroupTitles.length) ? `<div class="audit-subbox">
    <div class="audit-subbox-head">
      <span>${esc(_L(`项目孤岛挂载审批 (${orphanList.length})`, `Orphan Attachment Review (${orphanList.length})`))}</span>
      <span class="subtle">${esc(_L('互证通过项可一键修复；主题待确认项可手动指定目标章节', 'Corroborated items auto-fix in one click; review ambiguous items below'))}</span>
    </div>
    ${orphanList.map(o => {
      const recGroup = o.suggested_group || o.workspace_group_hint || activeGroupTitles[0] || '';
      const opts = activeGroupTitles.map(g =>
        `<option value="${esc(g)}"${g === recGroup ? ' selected' : ''}>${esc(g)}</option>`
      ).join('');
      return `<div class="orphan-row">
        <div style="min-width:0;flex:1 1 220px">
          <button class="btn ghost sm" type="button" data-jump-hot="${esc(o.id)}" style="padding:0 4px;font-weight:600;color:var(--ink)">${esc(o.title)}</button>
          <span class="subtle">${o.suggested_group ? _L(' · 自动互证推荐', ' · corroborated match') : (o.workspace_group_hint ? _L(' · 同目录灰区待确认', ' · same-workspace hint') : '')}</span>
        </div>
        <div style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap">
          <select class="orphan-row-select" data-orphan-sel="${esc(o.id)}" aria-label="${esc(_L('选择挂载章节', 'Select target group'))}">${opts}</select>
          <button class="btn sm" type="button" data-orphan-attach="${esc(o.id)}">${esc(_L('挂载', 'Attach'))}</button>
        </div>
      </div>`;
    }).join('')}
  </div>` : '';

  const hotGovernanceHtml = (hotUnlinked.length || hotRunbooks.length) ? `<div class="audit-subbox">
    <div class="audit-subbox-head">
      <span>${esc(_L('高召回晋升与入册候选', 'High-Recall Promotion & Linking Candidates'))}</span>
      <span class="subtle">${esc(_L('点击标题审阅原文，或一键提炼为标准 runbooks/SKILL.md', 'Click a title to review, or promote directly to runbooks/SKILL.md'))}</span>
    </div>
    ${hotUnlinked.length ? `<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap"><span class="badge cat-troubleshooting">${esc(_L(`高热未入册孤岛 (${hotUnlinked.length})`, `Hot Unlinked (${hotUnlinked.length})`))}</span>${hotUnlinked.slice(0, 6).map(item => `<button class="quick-chip" type="button" data-jump-hot="${esc(item.id)}">${esc(item.title)} (🔥${esc(item.recall_count)})</button>`).join('')}</div>` : ''}
    ${hotRunbooks.length ? `<div style="display:flex;flex-direction:column;gap:5px;margin-top:4px;min-width:0"><span class="badge cat-tip" style="align-self:flex-start">${esc(_L(`高频晋升候选 (${audit.hot_unpromoted_total ?? hotRunbooks.length})`, `Runbook Candidates (${audit.hot_unpromoted_total ?? hotRunbooks.length})`))}</span>${hotRunbooks.slice(0, 5).map(item => `<div class="bloated-row">
      <button class="btn ghost sm candidate-title-btn" type="button" data-jump-hot="${esc(item.id)}" title="${esc(item.title)}"><span class="candidate-title-text">${esc(item.title)}</span><span class="subtle" style="flex-shrink:0">(🔥${esc(item.recall_count)})</span></button>
      <button class="btn sm" type="button" data-promote-id="${esc(item.id)}" data-promote-title="${esc(item.title)}">${esc(_L('提炼 Runbook', 'Promote Runbook'))}</button>
    </div>`).join('')}</div>` : ''}
  </div>` : '';

  const stalePaths = Array.isArray(audit.stale_host_paths) ? audit.stale_host_paths : [];
  const staleTemporal = Array.isArray(audit.stale_temporal_notes) ? audit.stale_temporal_notes : [];
  const driftHtml = (stalePaths.length || staleTemporal.length) ? `<details style="margin:6px 0;font-size:12px">
    <summary style="cursor:pointer;color:var(--ink-secondary)">${esc(_L(`宿主机环境漂移与时点记忆提示（失效路径 ${stalePaths.length} · 超期时点说明 ${staleTemporal.length} · 仅只读参考）`, `Host Path Drift & Temporal Hints (missing paths: ${stalePaths.length} · stale notes: ${staleTemporal.length} · read-only)`))}</summary>
    <div class="audit-subbox" style="margin-top:6px">
      ${stalePaths.slice(0, 10).map(p => {
        const loc = (p && typeof p === 'object' && p.group) ? `${p.source} · ${p.group} · L${p.line}` : ((p && typeof p === 'object' && p.source) ? `${p.source} · L${p.line}` : '');
        return `<div class="subtle">${esc(_L('路径不存在：', 'Missing path: '))}<code>${esc(typeof p === 'string' ? p : (p.path || JSON.stringify(p)))}</code>${loc ? ` (${esc(loc)})` : ''}</div>`;
      }).join('')}
      ${staleTemporal.slice(0, 6).map(t => {
        const hdr = (t && typeof t === 'object' && t.group) ? `[${t.group} · L${t.line} · ${t.date} · ${t.age_days}d]` : '';
        const bodyTxt = typeof t === 'string' ? t : (t.excerpt || t.title || JSON.stringify(t));
        return `<div class="subtle">${esc(_L('待复核时点表述：', 'Temporal note to review: '))}${hdr ? `<strong>${esc(hdr)}</strong> ` : ''}${esc(bodyTxt)}</div>`;
      }).join('')}
    </div>
  </details>` : '';

  const coldBtnHtml = coldCount > 0
    ? `<button class="quick-chip" type="button" data-filter-cold="1" title="${esc(_L('在搜索与编辑页筛选全部 30 天零召回冷档案', 'Filter all 30-day zero-recall cold records in Search & Edit'))}">${esc(_L(`30天冷档案 ${coldCount} 篇${audit.unlinked_cold_l2_count ? ` (游离 ${audit.unlinked_cold_l2_count})` : ''} →`, `30d Cold Records: ${coldCount}${audit.unlinked_cold_l2_count ? ` (${audit.unlinked_cold_l2_count} unlinked)` : ''} →`))}</button>`
    : `<span>${esc(_L('30天冷档案 0 篇', '30d Cold Records: 0'))}</span>`;

  $('audit-summary-body').innerHTML = `
    <div style="display:flex;gap:14px;flex-wrap:wrap;align-items:center;color:var(--ink-secondary);font-size:12px;margin-bottom:6px">
      <span>${esc(_L('跨层断链：', 'Dangling links: '))}<strong>${esc(dangling)}</strong></span>
      <span>${esc(_L('待挂载孤岛：', 'Attachable orphans: '))}<strong>${esc(attachable)}</strong>${unscopedAttachable ? esc(_L(` (+无工作区 ${unscopedAttachable})`, ` (+${unscopedAttachable} unscoped)`)) : ''}</span>
      <span>${esc(_L('搜索型独立记录：', 'Search-only records: '))}<strong>${esc(searchOnly)}</strong> (${esc(_L(`无固定仓库 ${audit.unscoped_unlinked_count ?? 0}`, `${audit.unscoped_unlinked_count ?? 0} unscoped`))})</span>
      <span>${esc(_L('超长章节 (>4k字)：', 'Bloated (>4k): '))}<strong>${esc(bloated)}</strong></span>
      ${nearDups.length ? `<span style="color:var(--amber-ink)">${esc(_L('L0 近重复：', 'Near-dup L0: '))}<strong>${esc(nearDups.length)}</strong></span>` : ''}
      <span>${esc(_L('累计召回：', 'Total recalls: '))}<strong>${esc(st.total_recalls ?? 0)}</strong> (${esc(_L(`${st.recalled_count ?? 0} 篇`, `${st.recalled_count ?? 0} docs`))})</span>
      ${coldBtnHtml}
    </div>
    ${issueLines.length ? `<ul style="margin:6px 0 8px 18px;padding:0;font-size:12px;color:var(--ink-secondary);line-height:1.55">${issueLines.join('')}</ul>` : ''}
    ${nearDupBoxHtml}
    ${bloatedBoxHtml}
    <div class="audit-section-grid">
      ${orphanBoxHtml}
      ${hotGovernanceHtml}
    </div>
    ${searchOnly ? `<details style="margin:6px 0;font-size:12px"><summary style="cursor:pointer;color:var(--ink-secondary)">${esc(_L(`展开仅通过搜索召回的跨主题记录 (${searchOnly})`, `Show search-only cross-topic records (${searchOnly})`))}</summary><div style="display:flex;flex-wrap:wrap;gap:5px;margin-top:6px">${(audit.search_only_orphan_records || []).map(item => `<button class="quick-chip" type="button" data-jump-hot="${esc(item.id)}">${esc(item.title)}</button>`).join('')}</div></details>` : ''}
    ${driftHtml}
    ${topList ? `<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-top:4px"><span style="font-size:11.5px;color:var(--muted)">${esc(_L('高频召回 Top 5：', 'Top 5 Recalled:'))}</span>${topList}</div>` : ''}
  `;

  if (typeof $('audit-summary-body').querySelectorAll === 'function') {
    if (nearDups.length) bindNearDupHandlers($('audit-summary-body'), nearDups);
    $('audit-summary-body').querySelectorAll('[data-compact-group]').forEach(btn => {
      btn.onclick = () => triggerCompactGroupPreview(btn.dataset.compactGroup);
    });
    $('audit-summary-body').querySelectorAll('[data-promote-id]').forEach(btn => {
      btn.onclick = () => triggerPromoteRunbookPreview([btn.dataset.promoteId], btn.dataset.promoteTitle || btn.dataset.promoteId);
    });
    $('audit-summary-body').querySelectorAll('[data-jump-hot]').forEach(btn => {
      btn.onclick = async () => {
        const id = btn.dataset.jumpHot;
        isCreatingNew = false;
        coldOnlyFilter = false;
        switchView('memories', { skipAutoSelect: true });
        await selectRecord(id);
      };
    });
    $('audit-summary-body').querySelectorAll('[data-filter-cold]').forEach(btn => {
      btn.onclick = () => {
        isCreatingNew = false;
        coldOnlyFilter = true;
        current = null;
        ['q', 'tier-filter', 'agent', 'scope-filter', 'category', 'workspace'].forEach(id => {
          if ($(id)) $(id).value = '';
        });
        if ($('status')) $('status').value = 'active';
        switchView('memories');
      };
    });
    $('audit-summary-body').querySelectorAll('[data-orphan-attach]').forEach(btn => {
      btn.onclick = () => {
        const rid = btn.dataset.orphanAttach;
        const sel = $('audit-summary-body').querySelector(`[data-orphan-sel="${CSS && CSS.escape ? CSS.escape(rid) : rid}"]`);
        attachRecordToGroup(rid, sel ? sel.value : '');
      };
    });
  }
}

if ($('audit-include-unscoped')) {
  $('audit-include-unscoped').addEventListener('change', () => {
    loadPrivacy({ skipActionSync: true }).catch(report);
  });
}

function getActionUiMeta() {
  return {
    'scan': {
      buttons: [{ id: 'scan', idleText: _L('立即扫描', 'Scan Now'), busyText: _L('执行中…', 'Running…') }],
    },
    'consolidate': {
      buttons: [
        { id: 'consolidate', idleText: _L('立即归并', 'Consolidate Now'), busyText: _L('执行中…', 'Running…') },
        { id: 'ins-consolidate-now', idleText: _L('立即归并待处理 L2 变更', 'Consolidate Pending L2 Now'), busyText: _L('执行中…', 'Running…') },
      ],
    },
    'sync-instructions': {
      buttons: [
        { id: 'sync', idleText: _L('立即同步指令', 'Sync Instructions'), busyText: _L('执行中…', 'Running…') },
        { id: 'ins-sync-now', idleText: _L('立即同步至已配置目标', 'Sync to Targets Now'), busyText: _L('执行中…', 'Running…') },
      ],
    },
    'reindex': {
      buttons: [{ id: 'reindex', idleText: _L('重建搜索索引', 'Reindex'), busyText: _L('执行中…', 'Running…') }],
    },
    'audit-fix': {
      buttons: [{ id: 'audit-fix-btn', idleText: _L('一键修复断链与孤岛', 'Auto-Fix Links & Orphans'), busyText: _L('修复中…', 'Fixing…') }],
    },
  };
}

let serverActionStates = {};
const localInflightActions = new Set();
let actionPollTimer = null;
let pageUnloading = false;
if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  window.addEventListener('beforeunload', () => { pageUnloading = true; });
}

function readWatchedActions() {
  try {
    if (typeof sessionStorage === 'undefined') return {};
    const raw = sessionStorage.getItem('trimemory_watched_actions');
    const parsed = raw ? JSON.parse(raw) : {};
    return (parsed && typeof parsed === 'object') ? parsed : {};
  } catch (e) {
    return {};
  }
}

function writeWatchedActions(map) {
  try {
    if (typeof sessionStorage !== 'undefined') {
      sessionStorage.setItem('trimemory_watched_actions', JSON.stringify(map || {}));
    }
  } catch (e) {}
}

function formatActionCompletionToast(action, r) {
  const res = r || {};
  if (action === 'consolidate') {
    if (res.status === 'skipped_clean') return _L('当前没有待归并的新变更，无需调用大模型', 'No dirty records to consolidate (0 LLM calls)');
    if (res.status === 'sync_deferred') return _L('归并后的指令同步仍在等待处理', 'Post-consolidation instruction sync is pending');
    if (res.status === 'aborted_concurrent_modification') return _L('归并期间检测到并发修改，已安全中止（未写盘），请稍后重试', 'Concurrent modification detected; safely aborted without writing');
    if (res.status === 'skipped_unverified') return _L('存在原始日志缺失或无法验证的脏记录，本次归并已跳过', 'Consolidation skipped due to unverified missing transcript');
    if (res.status === 'skipped_privacy_changed') return _L('归并期间检测到隐私拒记变更，本次补丁已中止发布', 'Privacy state changed mid-consolidation; patch aborted');
    if (Array.isArray(res.synced_targets)) {
      return formatSyncFeedback(res.synced_targets, res.status === 'recovered_pending' ? _L('已恢复未完成的归并', 'Recovered pending consolidation') : _L('归并已处理', 'Consolidation applied'));
    }
    return _L('归并完成，L1 主手册与 L0 摘要已更新', 'Consolidation completed; L1 handbook and L0 views updated');
  }
  if (action === 'scan') {
    if (res.status === 'partial_failure') {
      return _L(
        `扫描部分完成：写入 ${res.written ?? 0} 条，失败 ${res.failed ?? 0} 条，待重试 ${res.pending_failures ?? 0} 条`,
        `Scan partially completed: ${res.written ?? 0} written, ${res.failed ?? 0} failed, ${res.pending_failures ?? 0} retrying`
      );
    }
    return _L(
      `扫描完成：新增写入 L2 ${res.written ?? 0} 条，跳过 ${res.skipped ?? 0} 条`,
      `Scan complete: ${res.written ?? 0} written to L2, ${res.skipped ?? 0} skipped`
    );
  }
  if (action === 'reindex') {
    const missing = Array.isArray(res.missing_sources) ? res.missing_sources : [];
    return missing.length
      ? _L(`索引已检查：${missing.length} 条记录来源文件缺失，数据库记录已保留`, `Reindex checked: ${missing.length} missing source file(s); DB records preserved`)
      : _L('已从磁盘 Markdown 文件更新搜索索引', 'Rebuilt search index from disk Markdown files');
  }
  if (action === 'sync-instructions') {
    return formatSyncFeedback(res.synced_targets, _L('指令同步已执行', 'Instruction sync completed'));
  }
  if (action === 'audit-fix') {
    const rep = res.repair || {};
    const rm = (rep.removed_dangling || []).length;
    const rp = (rep.repointed || []).length;
    const at = (rep.attached_orphans || []).length;
    return rep.changed
      ? _L(`修复完成：移除死链 ${rm} 处，重指向 ${rp} 处，补挂孤岛 ${at} 篇`, `Fixed: ${rm} dangling removed, ${rp} repointed, ${at} orphan(s) attached`)
      : _L('当前引用无需修改', 'All links are already clean');
  }
  return _L('操作已完成', 'Action completed');
}

function syncActionButtonsDom() {
  Object.entries(getActionUiMeta()).forEach(([action, meta]) => {
    const st = serverActionStates[action] || {};
    const busy = Boolean(st.running) || localInflightActions.has(action);
    (meta.buttons || []).forEach(bcfg => {
      const el = $(bcfg.id);
      if (!el) return;
      el.disabled = busy;
      el.textContent = busy ? bcfg.busyText : bcfg.idleText;
    });
  });
}

function scheduleActionPoll() {
  if (actionPollTimer) return;
  actionPollTimer = setTimeout(async () => {
    actionPollTimer = null;
    try {
      const res = await api('actions');
      if (res && res.actions) {
        await applyServerActions(res.actions);
      }
    } catch (e) {}
  }, 1000);
}

async function applyServerActions(actionsMap) {
  if (!actionsMap || typeof actionsMap !== 'object') return;
  serverActionStates = actionsMap;
  const watched = readWatchedActions();
  let watchedChanged = false;
  let anyRunning = false;
  const completedNotifications = [];

  Object.keys(getActionUiMeta()).forEach(action => {
    const st = actionsMap[action] || {};
    if (st.running) {
      anyRunning = true;
      if (!watched[action] || watched[action].runId !== st.run_id) {
        watched[action] = { runId: st.run_id || 0, clickedAt: st.started_at || (Date.now() / 1000) };
        watchedChanged = true;
      }
      return;
    }
    const w = watched[action];
    if (w && !localInflightActions.has(action)) {
      const matchedRun = (w.runId && st.run_id === w.runId && st.status !== 'running' && st.finished_at) ||
                         (!w.runId && st.finished_at && st.finished_at >= (w.clickedAt || 0) - 1);
      if (matchedRun) {
        delete watched[action];
        watchedChanged = true;
        completedNotifications.push({ action, state: st });
      } else if (!st.running && st.status === 'idle') {
        delete watched[action];
        watchedChanged = true;
      }
    }
  });

  if (watchedChanged) writeWatchedActions(watched);
  syncActionButtonsDom();

  if (anyRunning || localInflightActions.size > 0) {
    scheduleActionPoll();
  } else if (actionPollTimer) {
    clearTimeout(actionPollTimer);
    actionPollTimer = null;
  }

  if (completedNotifications.length) {
    try {
      if ($('privacy') && !$('privacy').hidden) await loadPrivacy({ skipActionSync: true });
      if ($('explorer') && !$('explorer').hidden) await loadTree();
      await refreshSidebarCounts({ skipActionSync: true });
    } catch (e) {}
    completedNotifications.forEach(({ action, state }) => {
      if (state.status === 'error') {
        message(state.error || _L('操作执行失败', 'Action failed'));
      } else {
        message(formatActionCompletionToast(action, state.result || {}));
      }
    });
  }
}

async function runAction(action, payload = {}) {
  if (localInflightActions.has(action) || (serverActionStates[action] && serverActionStates[action].running)) {
    return;
  }
  localInflightActions.add(action);
  const watched = readWatchedActions();
  watched[action] = { runId: 0, clickedAt: Date.now() / 1000 };
  writeWatchedActions(watched);
  syncActionButtonsDom();
  scheduleActionPoll();

  try {
    const r = await api('actions/' + action, 'POST', payload);
    localInflightActions.delete(action);
    const curWatched = readWatchedActions();
    delete curWatched[action];
    writeWatchedActions(curWatched);
    if (serverActionStates[action]) {
      serverActionStates[action] = { ...serverActionStates[action], running: false, status: 'ok', result: r };
    }
    syncActionButtonsDom();
    if ($('privacy') && !$('privacy').hidden) await loadPrivacy({ skipActionSync: true });
    if (($('explorer') && !$('explorer').hidden) || action === 'audit-fix') await loadTree();
    await refreshSidebarCounts({ skipActionSync: true });
    message(formatActionCompletionToast(action, r));
  } catch (e) {
    localInflightActions.delete(action);
    if (pageUnloading) return;
    try {
      const latest = await api('actions');
      if (latest && latest.actions) {
        serverActionStates = latest.actions;
        if (latest.actions[action] && latest.actions[action].running) {
          syncActionButtonsDom();
          scheduleActionPoll();
          return;
        }
      }
    } catch (ignore) {}
    const curWatched = readWatchedActions();
    delete curWatched[action];
    writeWatchedActions(curWatched);
    syncActionButtonsDom();
    report(e);
  }
}

if ($('audit-fix-btn')) {
  $('audit-fix-btn').onclick = () => {
    const includeUnscoped = Boolean($('audit-include-unscoped') && $('audit-include-unscoped').checked);
    runAction('audit-fix', { include_unscoped: includeUnscoped });
  };
}

if (HAS_DOM) {
  if ($('consolidate-preview')) {
    $('consolidate-preview').onclick = () => triggerConsolidatePreview();
  }
  if ($('audit-purge-preview-btn')) {
    $('audit-purge-preview-btn').onclick = async () => {
      const btn = $('audit-purge-preview-btn');
      btn.disabled = true;
      btn.textContent = _L('扫描中…', 'Scanning…');
      try {
        const res = await api('actions/audit-purge', 'POST', {
          purge_noise: true,
          prune_state: true,
          archive_cold: true,
          cold_days: 90,
          dry_run: true,
        });
        renderAuditToolResult('audit-purge', res);
      } catch (e) { report(e); } finally {
        btn.disabled = false;
        btn.textContent = _L('净化/裁剪预览', 'Purge / Prune Preview');
      }
    };
  }
  if ($('audit-eval-search-btn')) {
    $('audit-eval-search-btn').onclick = async () => {
      const btn = $('audit-eval-search-btn');
      btn.disabled = true;
      btn.textContent = _L('评测中…', 'Running…');
      try {
        const res = await api('actions/eval-search', 'POST', { top_k: 5, sample_limit: 30 });
        renderAuditToolResult('eval-search', res);
      } catch (e) { report(e); } finally {
        btn.disabled = false;
        btn.textContent = _L('检索自检', 'Search Recall Check');
      }
    };
  }
  ['scan', 'consolidate', 'reindex', 'sync'].forEach(id => {
    if (!$(id)) return;
    $(id).onclick = () => {
      const path = id === 'sync' ? 'sync-instructions' : id;
      runAction(path);
    };
  });
}

let sidebarCountSeq = 0;

async function refreshSidebarCounts(opts = {}) {
  const seq = ++sidebarCountSeq;
  try {
    const [info, r, sched] = await Promise.all([api('stats'), api('rules'), api('schedule')]);
    if (seq !== sidebarCountSeq) return;
    const st = info.stats || {};
    if ($('nav-mem-count')) $('nav-mem-count').textContent = String(st.active_count ?? 0);
    if ($('nav-rule-count')) $('nav-rule-count').textContent = String((r.tips || []).length + (r.preferences || []).length);
    syncCodexRuleTag(info);
    if (info.memory_home && $('home-path')) $('home-path').textContent = info.memory_home;
    if (sched && sched.schedule) applyDynamicScheduleLabels(sched.schedule);
    if (info.actions && !opts.skipActionSync) await applyServerActions(info.actions);
  } catch (e) {}
}

// Global Workbench Keyboard Shortcuts (1-4 view switch, Cmd+K search, Cmd+S save, Esc close drawer)
if (HAS_DOM && typeof document.addEventListener === 'function') {
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && $('preview-drawer') && !$('preview-drawer').hidden) {
      e.preventDefault();
      closePreviewDrawer();
      return;
    }
    if (e.key === 'Escape' && $('history-drawer') && !$('history-drawer').hidden) {
      e.preventDefault();
      closeHistoryDrawer();
      return;
    }
    const tag = (e.target && e.target.tagName) || '';
    const inInput = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (e.target && e.target.isContentEditable);
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      isCreatingNew = false;
      switchView('memories');
      setTimeout(() => { if ($('q')) $('q').focus(); }, 30);
      return;
    }
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 's') {
      if ($('memories') && !$('memories').hidden && $('save') && !$('save').disabled) {
        e.preventDefault();
        $('save').click();
      } else if ($('rules') && !$('rules').hidden && $('save-rules') && !$('save-rules').disabled) {
        e.preventDefault();
        $('save-rules').click();
      } else if ($('privacy') && !$('privacy').hidden) {
        if (providersDirty && $('save-providers') && !$('save-providers').disabled) {
          e.preventDefault();
          $('save-providers').click();
        } else if ($('save-schedule') && !$('save-schedule').disabled) {
          e.preventDefault();
          $('save-schedule').click();
        }
      }
      return;
    }
    if (!inInput && !e.metaKey && !e.ctrlKey && !e.altKey) {
      const map = { '1': 'explorer', '2': 'memories', '3': 'rules', '4': 'privacy', '5': 'importer' };
      if (map[e.key]) {
        e.preventDefault();
        if (map[e.key] === 'memories') isCreatingNew = false;
        switchView(map[e.key]);
      }
    }
  });
}

function rerenderActiveUiForLanguage() {
  if (typeof globalThis !== 'undefined' && typeof globalThis.applyI18nToDom === 'function') {
    globalThis.applyI18nToDom();
  }
  populateScheduleTimeSelects();
  if ($('toggle-md-mode')) $('toggle-md-mode').textContent = mdRenderMode ? _L('源码', 'Source') : _L('排版', 'Rendered');
  if ($('toggle-rule-mode')) $('toggle-rule-mode').textContent = ruleRawMode ? _L('切换为逐条卡片模式', 'Switch to Card View') : _L('切换为批量文本模式', 'Switch to Bulk Text');
  syncActionButtonsDom();
  if (treeData) {
    renderTree();
    renderInspector();
  }
  fill();
  if ($('memories') && !$('memories').hidden) {
    loadMemories(false).catch(() => {});
  }
  if ($('rules') && !$('rules').hidden) {
    loadRules().catch(() => {});
  } else if (rulesLoadedOnce) {
    renderRuleCards('tips');
    renderRuleCards('prefs');
    markRulesDirty(rulesDirty);
  }
  if (lastSchedulePayload) renderScheduleCard(lastSchedulePayload);
  if (lastProvidersPayload) rerenderProvidersCardLabels();
  if (lastPrivacyStats) {
    renderSyncBudgetStrip('privacy-budget-strip', lastPrivacyStats);
    const st = lastPrivacyStats.stats || {};
    const consTime = savedScheduleSnapshot
      ? `${pad2(savedScheduleSnapshot.consolidate_hour)}:${pad2(savedScheduleSnapshot.consolidate_minute)}`
      : '04:00';
    renderPrivacyMetrics(st, consTime, allSessions.filter(x => x.ignored).length);
  }
  if (lastRunsPayload) renderLastRunsStrip(lastRunsPayload);
  if (lastTelemetryPayload) renderTelemetryStrip(lastTelemetryPayload);
  if (lastAuditPayload && lastPrivacyStats) renderAuditCard(lastAuditPayload, lastPrivacyStats.stats || {});
  renderSessionsList();
  if (importSourcesPayload) renderImportSources();
  if (importPreviewItems.length) {
    renderImportItemsList();
    renderImportInspector();
    updateImportCommitBar();
  }
  if ($('import-toggle-md')) $('import-toggle-md').textContent = importMdRenderMode ? _L('源码', 'Source') : _L('排版', 'Rendered');
  if (importLastResult) renderImportResultBanner(importLastResult);
  if ($('history-drawer') && !$('history-drawer').hidden && historyPayload) renderHistoryDrawerBody();
  if ($('preview-drawer') && !$('preview-drawer').hidden && previewState) renderPreviewDrawerBody();
}

// ==================== 5. Multi-Agent Memory Importer ====================
let importMode = 'local'; // 'local' | 'paste'
let importSourcesPayload = null;
let selectedLocalSource = 'claude_code';
let selectedPasteSource = 'chatgpt';
let importUploadedFiles = []; // [{name, content, size}]
let importPreviewItems = [];
let importPreviewWarnings = [];
let importSelectedIdx = -1;
let importStatusFilter = 'all';
let importMdRenderMode = true;
let importBusy = false;
let importLastResult = null;

function importStatusMeta(status) {
  const table = {
    new: { label: _L('新增', 'New'), cls: 'import-status-new' },
    updated: { label: _L('更新', 'Updated'), cls: 'import-status-updated' },
    unchanged: { label: _L('未变更', 'Unchanged'), cls: 'import-status-unchanged' },
    duplicate: { label: _L('重复内容', 'Duplicate'), cls: 'import-status-duplicate' },
  };
  return table[status] || table.new;
}

function setImportMode(mode) {
  importMode = mode === 'paste' ? 'paste' : 'local';
  if ($('import-panel-local')) $('import-panel-local').hidden = importMode !== 'local';
  if ($('import-panel-paste')) $('import-panel-paste').hidden = importMode !== 'paste';
  if ($('import-tab-local')) {
    $('import-tab-local').classList.toggle('active', importMode === 'local');
    $('import-tab-local').setAttribute('aria-selected', String(importMode === 'local'));
  }
  if ($('import-tab-paste')) {
    $('import-tab-paste').classList.toggle('active', importMode === 'paste');
    $('import-tab-paste').setAttribute('aria-selected', String(importMode === 'paste'));
  }
}

async function loadImporter(forceReload = false) {
  if (importSourcesPayload && !forceReload) {
    renderImportSources();
    return;
  }
  if ($('import-detect-summary')) {
    $('import-detect-summary').textContent = _L('正在探测本机 Agent 记忆目录…', 'Scanning local agent memory directories…');
  }
  try {
    const res = await api('import/sources');
    importSourcesPayload = res;
    const localList = (res.sources || []).filter(s => s.kind === 'local');
    const firstDetected = localList.find(s => s.detected);
    if (!forceReload && firstDetected) {
      selectedLocalSource = firstDetected.id;
    } else if (!localList.some(s => s.id === selectedLocalSource) && localList.length) {
      selectedLocalSource = localList[0].id;
    }
    renderImportSources();
  } catch (e) {
    if ($('import-detect-summary')) $('import-detect-summary').textContent = '';
    report(e);
  }
}

function renderImportSources() {
  const grid = $('import-source-grid');
  if (!grid || !importSourcesPayload) return;
  const localSources = (importSourcesPayload.sources || []).filter(s => s.kind === 'local');
  const detectedCount = Number(importSourcesPayload.local_detected_count || 0);
  const totalItems = Number(importSourcesPayload.total_detected_items || 0);

  if ($('import-detect-summary')) {
    $('import-detect-summary').textContent = detectedCount > 0
      ? _L(`已自动检出 ${detectedCount} 个本机源 · 共 ${totalItems} 篇记忆/规则文档`, `Detected ${detectedCount} local source(s) · ${totalItems} document(s)`)
      : _L('未检出默认本机记忆目录 — 可指定项目路径或切换至「导出文本 / Markdown」', 'No default local agent memories found — specify a folder path or switch to Exported Text / Markdown');
  }
  if ($('import-scan-all-btn')) {
    $('import-scan-all-btn').disabled = detectedCount === 0 || importBusy;
  }

  grid.innerHTML = localSources.map(src => {
    const isSel = src.id === selectedLocalSource;
    const name = _getLang() === 'zh' ? src.name_zh : src.name_en;
    const desc = _getLang() === 'zh' ? src.desc_zh : src.desc_en;
    const pill = src.detected
      ? `<span class="import-pill-found">${esc(_L(`检出 ${src.item_count} 项`, `Found ${src.item_count}`))}</span>`
      : `<span class="import-pill-empty">${esc(src.id === 'markdown' ? _L('指定路径', 'Custom path') : _L('可填路径', 'Not found'))}</span>`;
    const pathHint = (src.detected_paths && src.detected_paths.length)
      ? src.detected_paths[0]
      : ((src.default_paths && src.default_paths[0]) || '');
    return `<button type="button" class="import-source-card${isSel ? ' selected' : ''}" data-local-source="${esc(src.id)}">
      <div class="import-source-top">
        <span class="import-source-name">${esc(name)}</span>
        ${pill}
      </div>
      <div class="import-source-desc">${esc(desc)}</div>
      <div class="import-source-path" title="${esc(pathHint)}">${esc(pathHint)}</div>
    </button>`;
  }).join('');

  grid.querySelectorAll('[data-local-source]').forEach(btn => {
    btn.onclick = () => {
      selectedLocalSource = btn.dataset.localSource;
      renderImportSources();
      const spec = localSources.find(x => x.id === selectedLocalSource);
      if (spec && spec.detected && !($('import-local-path') && $('import-local-path').value.trim())) {
        runLocalImportPreview(selectedLocalSource).catch(report);
      } else if ($('import-local-path')) {
        $('import-local-path').focus();
      }
    };
  });

  const activeSpec = localSources.find(x => x.id === selectedLocalSource);
  if ($('import-active-source-pill') && activeSpec) {
    $('import-active-source-pill').textContent = _getLang() === 'zh' ? activeSpec.name_zh : activeSpec.name_en;
  }
}

function renderUploadedFileChips() {
  const box = $('import-file-chips');
  if (!box) return;
  if (!importUploadedFiles.length) {
    box.hidden = true;
    box.innerHTML = '';
    return;
  }
  box.hidden = false;
  box.innerHTML = importUploadedFiles.map((f, idx) => `<span class="import-file-chip">
    <span title="${esc(f.name)}">${esc(f.name)}</span>
    <span class="subtle">${esc(fmtBytesKb(f.size))}</span>
    <button type="button" data-remove-upload="${idx}" aria-label="${esc(_L('移除文件 ', 'Remove ') + f.name)}">×</button>
  </span>`).join('');
  box.querySelectorAll('[data-remove-upload]').forEach(btn => {
    btn.onclick = () => {
      const i = Number(btn.dataset.removeUpload);
      if (!Number.isNaN(i)) {
        importUploadedFiles.splice(i, 1);
        renderUploadedFileChips();
      }
    };
  });
}

async function addUploadedFiles(fileList) {
  const arr = Array.from(fileList || []);
  if (!arr.length) return;
  const maxBytes = 512 * 1024;
  let added = 0;
  for (const file of arr) {
    if (importUploadedFiles.length >= 100) {
      message(_L('最多一次上传 100 个文件', 'Maximum 100 files per batch'));
      break;
    }
    if (file.size > maxBytes) {
      message(_L(`跳过超大文件：${file.name}（超过 512 KB）`, `Skipped oversized file: ${file.name} (> 512 KB)`));
      continue;
    }
    try {
      const content = await file.text();
      if (content.includes('\u0000')) {
        message(_L(`跳过二进制文件：${file.name}`, `Skipped binary file: ${file.name}`));
        continue;
      }
      const existingIdx = importUploadedFiles.findIndex(x => x.name === file.name);
      const entry = { name: file.name, content, size: file.size };
      if (existingIdx >= 0) importUploadedFiles[existingIdx] = entry;
      else importUploadedFiles.push(entry);
      added++;
    } catch (e) {
      report(e);
    }
  }
  renderUploadedFileChips();
  if (added > 0) {
    message(_L(`已载入 ${added} 个文件，点击「解析并预览」查看拆分结果`, `Loaded ${added} file(s); click Parse & Preview to inspect`));
  }
}

async function runImportPreviewRequest(payload, triggerBtn) {
  if (importBusy) return;
  importBusy = true;
  const prevText = triggerBtn ? triggerBtn.textContent : '';
  if (triggerBtn) {
    triggerBtn.disabled = true;
    triggerBtn.textContent = _L('扫描解析中…', 'Scanning…');
  }
  if ($('import-result-banner')) $('import-result-banner').hidden = true;
  importLastResult = null;
  try {
    const res = await api('import/preview', 'POST', payload);
    importPreviewItems = Array.isArray(res.items) ? res.items : [];
    importPreviewWarnings = Array.isArray(res.warnings) ? res.warnings : [];
    importStatusFilter = 'all';
    importSelectedIdx = importPreviewItems.length ? 0 : -1;
    importBusy = false;
    renderImportWarnings();
    renderImportWorkbench();
    if (!importPreviewItems.length) {
      message(_L('未在该来源中找到可导入的文本或记忆文档', 'No importable memory documents found for this source'));
    } else {
      const c = res.counts || {};
      message(_L(
        `预览就绪：共 ${c.total || importPreviewItems.length} 项（新增 ${c.new || 0}，更新 ${c.updated || 0}，未变更/重复 ${(c.unchanged || 0) + (c.duplicate || 0)}）`,
        `Preview ready: ${c.total || importPreviewItems.length} item(s) (${c.new || 0} new, ${c.updated || 0} updated, ${(c.unchanged || 0) + (c.duplicate || 0)} unchanged/dup)`
      ));
    }
  } finally {
    importBusy = false;
    if (triggerBtn) {
      triggerBtn.disabled = false;
      triggerBtn.textContent = prevText;
    }
    renderImportSources();
    updateImportCommitBar();
  }
}

async function runLocalImportPreview(sourceOverride) {
  const source = sourceOverride || selectedLocalSource || 'auto';
  const rawPath = $('import-local-path') ? $('import-local-path').value.trim() : '';
  if (source === 'markdown' && !rawPath) {
    message(_L('请先填写本地 Markdown 文件或项目目录路径', 'Please enter a local Markdown file or folder path first'));
    if ($('import-local-path')) $('import-local-path').focus();
    return;
  }
  const btn = source === 'auto' ? $('import-scan-all-btn') : $('import-local-preview-btn');
  await runImportPreviewRequest({
    source,
    path: source === 'auto' ? '' : rawPath,
    default_category: $('import-local-category') ? $('import-local-category').value : '',
    default_applicability: $('import-local-scope') ? $('import-local-scope').value : 'universal',
    default_workspace: $('import-local-workspace') ? $('import-local-workspace').value.trim() : '',
    extra_tags: $('import-local-tags') ? $('import-local-tags').value.trim() : '',
  }, btn);
}

async function runPasteImportPreview() {
  const rawText = $('import-paste-text') ? $('import-paste-text').value.trim() : '';
  if (!rawText && !importUploadedFiles.length) {
    message(_L('请粘贴导出文本或先拖入/选择至少一个文件', 'Please paste exported text or upload at least one file first'));
    if ($('import-paste-text')) $('import-paste-text').focus();
    return;
  }
  await runImportPreviewRequest({
    source: selectedPasteSource || 'generic_text',
    text: rawText,
    files: importUploadedFiles.map(f => ({ name: f.name, content: f.content })),
    split_mode: $('import-split-mode') ? $('import-split-mode').value : 'auto',
    default_category: $('import-paste-category') ? $('import-paste-category').value : '',
    default_applicability: $('import-paste-scope') ? $('import-paste-scope').value : 'universal',
    default_workspace: $('import-paste-workspace') ? $('import-paste-workspace').value.trim() : '',
  }, $('import-paste-preview-btn'));
}

function renderImportWarnings() {
  const box = $('import-warnings-box');
  if (!box) return;
  if (!importPreviewWarnings.length) {
    box.hidden = true;
    box.innerHTML = '';
    return;
  }
  box.hidden = false;
  const shown = importPreviewWarnings.slice(0, 6);
  const more = importPreviewWarnings.length > 6 ? _L(` …及另外 ${importPreviewWarnings.length - 6} 条提示`, ` …and ${importPreviewWarnings.length - 6} more`) : '';
  box.innerHTML = `<strong>${esc(_L('扫描过滤提示：', 'Scanner notes: '))}</strong>${esc(shown.join(' · ') + more)}`;
}

function renderImportWorkbench() {
  const wb = $('import-workbench');
  if (!wb) return;
  wb.hidden = importPreviewItems.length === 0;
  if (wb.hidden) return;
  document.querySelectorAll('#import-status-tabs [data-ifilter]').forEach(b => {
    b.classList.toggle('active', b.dataset.ifilter === importStatusFilter);
  });
  renderImportItemsList();
  renderImportInspector();
  updateImportCommitBar();
}

function filteredImportIndices() {
  const out = [];
  importPreviewItems.forEach((it, idx) => {
    if (importStatusFilter === 'all') out.push(idx);
    else if (importStatusFilter === 'new' && it.import_status === 'new') out.push(idx);
    else if (importStatusFilter === 'updated' && it.import_status === 'updated') out.push(idx);
    else if (importStatusFilter === 'skipped' && (it.import_status === 'unchanged' || it.import_status === 'duplicate')) out.push(idx);
  });
  return out;
}

function renderImportItemsList() {
  const list = $('import-items-list');
  if (!list) return;
  const indices = filteredImportIndices();
  if ($('import-queue-counts')) {
    const selCount = importPreviewItems.filter(x => x.selected).length;
    $('import-queue-counts').textContent = `${selCount}/${importPreviewItems.length}`;
  }
  if (!indices.length) {
    list.innerHTML = `<div class="empty">${esc(_L('当前筛选条件下没有条目', 'No items match this status filter'))}</div>`;
    return;
  }
  list.innerHTML = indices.map(idx => {
    const it = importPreviewItems[idx];
    const st = importStatusMeta(it.import_status);
    const cm = catMeta(it.category);
    const activeCls = idx === importSelectedIdx ? ' selected' : '';
    const wsShort = it.workspace ? it.workspace.split('/').filter(Boolean).slice(-2).join('/') : '';
    return `<div class="import-item-row${activeCls}" data-import-row="${idx}">
      <input type="checkbox" class="import-item-check" data-import-check="${idx}" ${it.selected ? 'checked' : ''} aria-label="${esc(_L('勾选导入 ', 'Select ') + it.title)}">
      <div class="import-item-main">
        <div class="import-item-head">
          <span class="import-item-title">${esc(it.title)}</span>
          <span class="import-status-badge ${st.cls}">${esc(st.label)}</span>
        </div>
        <div class="import-item-meta">
          <span>${esc(agentLabel(it.source_id))}</span>
          <span>·</span>
          <span>${esc(cm.label)}</span>
          ${wsShort ? `<span>·</span><code title="${esc(it.workspace)}">${esc(wsShort)}</code>` : ''}
        </div>
      </div>
    </div>`;
  }).join('');

  list.querySelectorAll('[data-import-check]').forEach(cb => {
    cb.onclick = e => {
      e.stopPropagation();
      const idx = Number(cb.dataset.importCheck);
      if (!Number.isNaN(idx) && importPreviewItems[idx]) {
        importPreviewItems[idx].selected = Boolean(cb.checked);
        updateImportCommitBar();
        if ($('import-queue-counts')) {
          const selCount = importPreviewItems.filter(x => x.selected).length;
          $('import-queue-counts').textContent = `${selCount}/${importPreviewItems.length}`;
        }
      }
    };
  });
  list.querySelectorAll('[data-import-row]').forEach(row => {
    row.onclick = () => {
      const idx = Number(row.dataset.importRow);
      if (!Number.isNaN(idx)) {
        importSelectedIdx = idx;
        renderImportItemsList();
        renderImportInspector();
      }
    };
  });
}

function renderImportInspector() {
  const body = $('import-inspector-body');
  if (!body) return;
  const it = importPreviewItems[importSelectedIdx];
  if (!it) {
    if ($('import-inspector-title')) $('import-inspector-title').textContent = _L('条目审阅与编辑', 'Candidate Inspector');
    if ($('import-inspector-status')) $('import-inspector-status').innerHTML = '';
    body.innerHTML = `<div class="empty">${esc(_L('点击左侧任意预览条目，可在落盘前检查脱敏正文并调整分类、范围或工作区。', 'Select a candidate on the left to review and customize its metadata before importing.'))}</div>`;
    return;
  }
  const st = importStatusMeta(it.import_status);
  if ($('import-inspector-title')) $('import-inspector-title').textContent = it.title;
  if ($('import-inspector-status')) {
    $('import-inspector-status').innerHTML = `<span class="import-status-badge ${st.cls}">${esc(st.label)}</span>`;
  }

  const catOptions = ['note', 'preference', 'tip', 'troubleshooting', 'runbook', 'rollout'].map(c =>
    `<option value="${c}"${it.category === c ? ' selected' : ''}>${esc(catMeta(c).label)}</option>`
  ).join('');
  const scopeOptions = ['universal', 'agy_only', 'codex_only', 'unknown'].map(s =>
    `<option value="${s}"${it.applicability === s ? ' selected' : ''}>${esc(scopeMeta(s).label)}</option>`
  ).join('');

  body.innerHTML = `
    <div class="import-inspector-origin">
      <strong>${esc(agentLabel(it.source_id))}</strong> · ${esc(it.origin_label || it.source_key)}
      ${it.existing_record_id ? `<span class="subtle"> · ${esc(_L('已有记录：', 'Existing: '))}<code>${esc(it.existing_record_id)}</code></span>` : ''}
    </div>
    <div class="field">
      <label class="field-label" for="imp-edit-title">${esc(_L('标题', 'Title'))}</label>
      <input type="text" id="imp-edit-title" value="${esc(it.title)}">
    </div>
    <div class="import-inspector-meta-grid">
      <div class="field">
        <label class="field-label" for="imp-edit-cat">${esc(_L('记忆分类', 'Category'))}</label>
        <select id="imp-edit-cat">${catOptions}</select>
      </div>
      <div class="field">
        <label class="field-label" for="imp-edit-scope">${esc(_L('适用范围', 'Client Scope'))}</label>
        <select id="imp-edit-scope">${scopeOptions}</select>
      </div>
      <div class="field">
        <label class="field-label" for="imp-edit-ws">${esc(_L('关联工作区', 'Workspace'))}</label>
        <input type="text" id="imp-edit-ws" value="${esc(it.workspace || '')}" placeholder="${esc(_L('留空为全局', 'Optional (global if empty)'))}">
      </div>
    </div>
    <div class="field">
      <label class="field-label" for="imp-edit-tags">${esc(_L('标签（逗号分隔）', 'Tags (comma-separated)'))}</label>
      <input type="text" id="imp-edit-tags" value="${esc((it.tags || []).join(', '))}">
    </div>
    <div class="import-inspector-preview">${renderMarkdownHtml(it.body, importMdRenderMode)}</div>
  `;

  const titleInput = body.querySelector('#imp-edit-title');
  const catSelect = body.querySelector('#imp-edit-cat');
  const scopeSelect = body.querySelector('#imp-edit-scope');
  const wsInput = body.querySelector('#imp-edit-ws');
  const tagsInput = body.querySelector('#imp-edit-tags');

  if (titleInput) {
    titleInput.oninput = e => {
      it.title = e.target.value;
      if ($('import-inspector-title')) $('import-inspector-title').textContent = it.title || _L('未命名条目', 'Untitled');
      const rowTitle = document.querySelector(`[data-import-row="${importSelectedIdx}"] .import-item-title`);
      if (rowTitle) rowTitle.textContent = it.title;
    };
  }
  if (catSelect) {
    catSelect.onchange = e => {
      it.category = e.target.value;
      renderImportItemsList();
    };
  }
  if (scopeSelect) {
    scopeSelect.onchange = e => { it.applicability = e.target.value; };
  }
  if (wsInput) {
    wsInput.oninput = e => { it.workspace = e.target.value.trim(); };
  }
  if (tagsInput) {
    tagsInput.oninput = e => {
      it.tags = e.target.value.split(',').map(x => x.trim()).filter(Boolean);
    };
  }
}

function updateImportCommitBar() {
  const selected = importPreviewItems.filter(x => x.selected);
  const newCount = selected.filter(x => x.import_status === 'new').length;
  const updCount = selected.filter(x => x.import_status === 'updated').length;
  const forceCount = selected.filter(x => x.import_status === 'unchanged' || x.import_status === 'duplicate').length;
  if ($('import-commit-summary')) {
    $('import-commit-summary').textContent = selected.length
      ? _L(
          `将写入 ${selected.length} 条记忆至 L2（新增 ${newCount} · 更新 ${updCount}${forceCount ? ` · 强制覆盖 ${forceCount}` : ''}）`,
          `Ready to write ${selected.length} item(s) to L2 (${newCount} new · ${updCount} updated${forceCount ? ` · ${forceCount} forced` : ''})`
        )
      : _L('未勾选任何待导入条目', 'No items selected for import');
  }
  if ($('import-execute-btn')) {
    $('import-execute-btn').disabled = selected.length === 0 || importBusy;
    $('import-execute-btn').textContent = selected.length
      ? _L(`导入已勾选 (${selected.length})`, `Import Selected (${selected.length})`)
      : _L('导入已勾选条目', 'Import Selected');
  }
}

function renderImportResultBanner(res) {
  const banner = $('import-result-banner');
  if (!banner || !res) return;
  banner.hidden = false;
  const imported = Number(res.imported || 0);
  const updated = Number(res.updated || 0);
  const skipped = Number(res.skipped || 0);
  const backupPart = res.backup ? _L(` · 备份于 ${res.backup.split('/').slice(-2).join('/')}`, ` · backed up to ${res.backup.split('/').slice(-2).join('/')}`) : '';
  const consPart = res.consolidation ? _L(' · 已同步触发 Stage-2 归并', ' · Stage-2 consolidation completed') : '';
  banner.innerHTML = `
    <div>
      <strong>${esc(_L('✓ 导入完成：', '✓ Import complete: '))}</strong>
      <span>${esc(_L(`新增 ${imported} 条，更新 ${updated} 条，跳过 ${skipped} 条`, `${imported} imported, ${updated} updated, ${skipped} skipped`) + backupPart + consPart)}</span>
    </div>
    <div class="import-result-actions">
      <button type="button" class="btn sm" id="import-goto-memories">${esc(_L('前往搜索与编辑查看 →', 'View in Search & Edit →'))}</button>
      ${!res.consolidation && (imported + updated) > 0 ? `<button type="button" class="btn primary sm" id="import-goto-consolidate">${esc(_L('去立即归并 L1/L0', 'Consolidate to L1/L0'))}</button>` : ''}
    </div>
  `;
  const gotoMemBtn = banner.querySelector('#import-goto-memories');
  const gotoConsBtn = banner.querySelector('#import-goto-consolidate');
  if (gotoMemBtn) {
    gotoMemBtn.onclick = () => { isCreatingNew = false; switchView('memories'); };
  }
  if (gotoConsBtn) {
    gotoConsBtn.onclick = () => { switchView('privacy'); };
  }
}

async function executeSelectedImport() {
  const selected = importPreviewItems.filter(x => x.selected);
  if (!selected.length || importBusy) return;
  importBusy = true;
  const btn = $('import-execute-btn');
  const prevText = btn ? btn.textContent : '';
  const runCons = Boolean($('import-run-consolidate') && $('import-run-consolidate').checked);
  const createBackup = !$('import-create-backup') || Boolean($('import-create-backup').checked);
  const hasForced = selected.some(x => x.import_status === 'unchanged');
  if (btn) {
    btn.disabled = true;
    btn.textContent = runCons ? _L('导入并归并中…', 'Importing & Consolidating…') : _L('写入中…', 'Importing…');
  }
  try {
    const res = await api('import/execute', 'POST', {
      items: selected,
      create_backup: createBackup,
      force_unchanged: hasForced,
      run_consolidate: runCons,
    });
    importLastResult = res;
    renderImportResultBanner(res);
    // Mark written items as unchanged in the current queue so double-clicking won't re-write
    const writtenIds = new Set((res.records || []).map(r => r.id));
    importPreviewItems.forEach(it => {
      if (writtenIds.has(it.record_id)) {
        it.import_status = 'unchanged';
        it.existing_record_id = it.record_id;
        it.selected = false;
      }
    });
    renderImportItemsList();
    renderImportInspector();
    updateImportCommitBar();
    await refreshSidebarCounts({ skipActionSync: true });
    message(_L(
      `成功导入 ${res.imported || 0} 条、更新 ${res.updated || 0} 条记忆`,
      `Imported ${res.imported || 0} and updated ${res.updated || 0} memory record(s)`
    ));
  } catch (e) {
    report(e);
  } finally {
    importBusy = false;
    if (btn) {
      btn.textContent = prevText;
    }
    updateImportCommitBar();
  }
}

if (HAS_DOM) {
  if ($('import-tab-local')) $('import-tab-local').onclick = () => setImportMode('local');
  if ($('import-tab-paste')) $('import-tab-paste').onclick = () => setImportMode('paste');
  if ($('import-rescan-btn')) $('import-rescan-btn').onclick = () => loadImporter(true);
  if ($('import-scan-all-btn')) $('import-scan-all-btn').onclick = () => runLocalImportPreview('auto').catch(report);
  if ($('import-local-form')) {
    $('import-local-form').addEventListener('submit', e => {
      e.preventDefault();
      runLocalImportPreview().catch(report);
    });
  }
  if ($('import-paste-form')) {
    $('import-paste-form').addEventListener('submit', e => {
      e.preventDefault();
      runPasteImportPreview().catch(report);
    });
  }
  if ($('import-paste-clear-btn')) {
    $('import-paste-clear-btn').onclick = () => {
      if ($('import-paste-text')) $('import-paste-text').value = '';
      importUploadedFiles = [];
      renderUploadedFileChips();
      if ($('import-file-input')) $('import-file-input').value = '';
    };
  }
  document.querySelectorAll('#import-paste-source-pills [data-paste-source]').forEach(btn => {
    btn.onclick = () => {
      selectedPasteSource = btn.dataset.pasteSource;
      document.querySelectorAll('#import-paste-source-pills [data-paste-source]').forEach(b => {
        b.classList.toggle('active', b.dataset.pasteSource === selectedPasteSource);
      });
    };
  });
  if ($('import-file-input')) {
    $('import-file-input').addEventListener('change', e => {
      addUploadedFiles(e.target.files).catch(report);
    });
  }
  if ($('import-dropzone')) {
    const dz = $('import-dropzone');
    ['dragenter', 'dragover'].forEach(ev => dz.addEventListener(ev, e => {
      e.preventDefault();
      dz.classList.add('drag-over');
    }));
    ['dragleave', 'drop'].forEach(ev => dz.addEventListener(ev, e => {
      e.preventDefault();
      dz.classList.remove('drag-over');
    }));
    dz.addEventListener('drop', e => {
      if (e.dataTransfer && e.dataTransfer.files) {
        addUploadedFiles(e.dataTransfer.files).catch(report);
      }
    });
  }
  document.querySelectorAll('#import-status-tabs [data-ifilter]').forEach(btn => {
    btn.onclick = () => {
      importStatusFilter = btn.dataset.ifilter;
      document.querySelectorAll('#import-status-tabs [data-ifilter]').forEach(b => {
        b.classList.toggle('active', b.dataset.ifilter === importStatusFilter);
      });
      renderImportItemsList();
    };
  });
  if ($('import-select-actionable')) {
    $('import-select-actionable').onclick = () => {
      importPreviewItems.forEach(it => { it.selected = it.import_status === 'new' || it.import_status === 'updated'; });
      renderImportItemsList();
      updateImportCommitBar();
    };
  }
  if ($('import-select-all')) {
    $('import-select-all').onclick = () => {
      importPreviewItems.forEach(it => { it.selected = true; });
      renderImportItemsList();
      updateImportCommitBar();
    };
  }
  if ($('import-select-none')) {
    $('import-select-none').onclick = () => {
      importPreviewItems.forEach(it => { it.selected = false; });
      renderImportItemsList();
      updateImportCommitBar();
    };
  }
  if ($('import-toggle-md')) {
    $('import-toggle-md').onclick = () => {
      importMdRenderMode = !importMdRenderMode;
      $('import-toggle-md').textContent = importMdRenderMode ? _L('源码', 'Source') : _L('排版', 'Rendered');
      renderImportInspector();
    };
  }
  if ($('import-execute-btn')) {
    $('import-execute-btn').onclick = () => executeSelectedImport();
  }
}

// ==================== Stage-1 / Stage-2 LLM Providers Config Panel ====================
let lastProvidersPayload = null;
let providersDirty = false;
const providerClearKeyFlags = { s1: false, s2: false };

const BUILTIN_PROVIDER_PRESETS = {
  agy_cli: { labelEn: 'Antigravity CLI (agy-cli)', labelZh: 'Antigravity CLI (agy-cli)', type: 'agy-cli', model: 'gemini-2.5-pro', reasoning_effort: 'medium', timeout_sec: 1800 },
  codex_cli: { labelEn: 'Codex CLI (codex-cli)', labelZh: 'Codex CLI (codex-cli)', type: 'codex-cli', model: 'o4-mini', timeout_sec: 600 },
  claude_cli: { labelEn: 'Claude Code CLI (claude-cli)', labelZh: 'Claude Code CLI (claude-cli)', type: 'claude-cli', model: 'claude-sonnet-4-5', timeout_sec: 600 },
  openai_responses: { labelEn: 'OpenAI Responses API', labelZh: 'OpenAI Responses 接口', type: 'openai-responses', base_url: 'https://api.openai.com/v1', api_key_env: 'OPENAI_API_KEY', model: 'gpt-4.1', reasoning_effort: '', strict_schema: true, timeout_sec: 300 },
  openai_chat: { labelEn: 'OpenAI Chat API', labelZh: 'OpenAI Chat 接口', type: 'openai-chat', base_url: 'https://api.openai.com/v1', api_key_env: 'OPENAI_API_KEY', model: 'gpt-4.1-mini', strict_schema: true, timeout_sec: 300 },
};

function isHttpProviderType(t) {
  return t === 'openai-responses' || t === 'openai-chat';
}

function providerModelPlaceholder(ptype, stageKey) {
  if (ptype === 'agy-cli') return 'gemini-2.5-pro';
  if (ptype === 'codex-cli') return 'o4-mini';
  if (ptype === 'claude-cli') return 'claude-sonnet-4-5';
  return stageKey === 's2' ? 'gpt-4.1' : 'gpt-4.1-mini';
}

function clearProviderTestResult(stageKey) {
  const resEl = $('prov-' + stageKey + '-test-res');
  if (resEl) {
    resEl.textContent = '';
    resEl.className = 'provider-test-res';
  }
}

function setProvidersDirty(flag) {
  providersDirty = Boolean(flag);
  if ($('prov-dirty-hint')) {
    $('prov-dirty-hint').textContent = providersDirty
      ? _L('● 有未保存的模型驱动修改', '● Unsaved provider changes')
      : _L('✓ 模型驱动配置已保存至 config.json', '✓ Provider settings saved in config.json');
    $('prov-dirty-hint').style.color = providersDirty ? 'var(--amber-ink)' : 'var(--emerald-ink)';
  }
}

function renderProviderCliBadges() {
  const box = $('prov-cli-badges');
  if (!box || !lastProvidersPayload) return;
  const clis = lastProvidersPayload.detected_clis || {};
  const order = [
    ['agy-cli', 'agy'],
    ['codex-cli', 'codex'],
    ['claude-cli', 'claude'],
  ];
  box.innerHTML = order.map(([ptype, name]) => {
    const info = clis[ptype] || {};
    const found = Boolean(info.found);
    const title = found
      ? `${name}: ${info.path}`
      : _L(`${name} 未在 PATH 或 ~/.local/bin 中检出`, `${name} not found in PATH or ~/.local/bin`);
    return `<span class="provider-cli-pill${found ? ' found' : ''}" title="${esc(title)}">${esc(name)} ${found ? '✓' : '—'}</span>`;
  }).join('');
}

function populateProviderPresetSelect(stageKey) {
  const sel = $('prov-' + stageKey + '-preset');
  if (!sel) return;
  const opts = [`<option value="">${esc(_L('套用预设…', 'Apply Preset…'))}</option>`];
  Object.entries(BUILTIN_PROVIDER_PRESETS).forEach(([k, v]) => {
    opts.push(`<option value="builtin:${esc(k)}">${esc(_getLang() === 'zh' ? v.labelZh : v.labelEn)}</option>`);
  });
  const userPresets = (lastProvidersPayload && lastProvidersPayload.presets) || {};
  Object.entries(userPresets).forEach(([k, v]) => {
    if (BUILTIN_PROVIDER_PRESETS[k]) return;
    if (!v || typeof v !== 'object' || !v.type) return;
    opts.push(`<option value="user:${esc(k)}">${esc(`${k} (${v.type})`)}</option>`);
  });
  sel.innerHTML = opts.join('');
}

function updateProviderStageHints(stageKey) {
  const ptype = $('prov-' + stageKey + '-type') ? $('prov-' + stageKey + '-type').value : 'openai-responses';
  const savedObj = lastProvidersPayload ? lastProvidersPayload[stageKey === 's1' ? 'stage1' : 'stage2'] : null;
  const clis = (lastProvidersPayload && lastProvidersPayload.detected_clis) || {};
  const cliInfo = clis[ptype] || {};

  const cliHint = $('prov-' + stageKey + '-clibin-hint');
  if (cliHint) {
    cliHint.textContent = cliInfo.found
      ? _L(`已检出本机路径：${cliInfo.path}`, `Detected local binary: ${cliInfo.path}`)
      : _L('未自动检出该 CLI，可手动填写绝对路径', 'CLI not auto-detected; enter an absolute path if installed');
  }

  const envHint = $('prov-' + stageKey + '-keyenv-hint');
  if (envHint) {
    const curEnv = $('prov-' + stageKey + '-keyenv') ? $('prov-' + stageKey + '-keyenv').value.trim() : '';
    if (!curEnv) {
      envHint.textContent = _L('不指定时默认读取 OPENAI_API_KEY', 'Defaults to OPENAI_API_KEY if omitted');
    } else if (savedObj && savedObj.api_key_env === curEnv) {
      envHint.textContent = savedObj.api_key_env_set
        ? _L(`✓ 环境变量 ${curEnv} 已设置`, `✓ Env var ${curEnv} is set`)
        : _L(`环境变量 ${curEnv} 当前进程未设置`, `Env var ${curEnv} not set in UI process`);
    } else {
      envHint.textContent = _L(`将从环境变量 ${curEnv} 读取密钥`, `Reads API key from env var ${curEnv}`);
    }
  }

  const keyHint = $('prov-' + stageKey + '-apikey-hint');
  const clearBtn = $('prov-' + stageKey + '-clearkey');
  const hasSavedKey = Boolean(savedObj && savedObj.has_api_key);
  if (keyHint) {
    if (providerClearKeyFlags[stageKey]) {
      keyHint.textContent = _L('保存后将清除已存内联密钥', 'Saved inline key will be cleared on save');
    } else if (hasSavedKey) {
      keyHint.textContent = _L(`已保存内联密钥 (${savedObj.api_key_masked || '••••'})`, `Saved key (${savedObj.api_key_masked || '••••'})`);
    } else {
      keyHint.textContent = _L('未存内联密钥（推荐使用环境变量）', 'No inline key stored (env var recommended)');
    }
  }
  if (clearBtn) {
    clearBtn.hidden = !hasSavedKey || providerClearKeyFlags[stageKey];
  }
}

function syncProviderStageVisibility(stageKey) {
  const typeEl = $('prov-' + stageKey + '-type');
  if (!typeEl) return;
  const ptype = typeEl.value;
  const isHttp = isHttpProviderType(ptype);
  if ($('prov-' + stageKey + '-cli-group')) $('prov-' + stageKey + '-cli-group').hidden = isHttp;
  if ($('prov-' + stageKey + '-http-group')) $('prov-' + stageKey + '-http-group').hidden = !isHttp;
  if ($('prov-' + stageKey + '-effort-wrap')) {
    const supportsEffort = ptype === 'agy-cli' || ptype === 'openai-responses';
    $('prov-' + stageKey + '-effort-wrap').hidden = !supportsEffort;
  }
  if ($('prov-' + stageKey + '-model')) {
    $('prov-' + stageKey + '-model').placeholder = providerModelPlaceholder(ptype, stageKey);
  }
  updateProviderStageHints(stageKey);
}

function fillProviderStageForm(stageKey, p) {
  if (!p) return;
  providerClearKeyFlags[stageKey] = false;
  if ($('prov-' + stageKey + '-type')) $('prov-' + stageKey + '-type').value = p.type || 'openai-responses';
  if ($('prov-' + stageKey + '-model')) $('prov-' + stageKey + '-model').value = p.model || '';
  if ($('prov-' + stageKey + '-clibin')) $('prov-' + stageKey + '-clibin').value = p.cli_bin || '';
  if ($('prov-' + stageKey + '-baseurl')) $('prov-' + stageKey + '-baseurl').value = p.base_url || '';
  if ($('prov-' + stageKey + '-keyenv')) $('prov-' + stageKey + '-keyenv').value = p.api_key_env || '';
  if ($('prov-' + stageKey + '-apikey')) {
    $('prov-' + stageKey + '-apikey').value = '';
    $('prov-' + stageKey + '-apikey').type = 'password';
  }
  if ($('prov-' + stageKey + '-togglekey')) {
    $('prov-' + stageKey + '-togglekey').setAttribute('aria-pressed', 'false');
    $('prov-' + stageKey + '-togglekey').textContent = _L('显示', 'Show');
  }
  if ($('prov-' + stageKey + '-strict')) $('prov-' + stageKey + '-strict').checked = p.strict_schema !== false;
  if ($('prov-' + stageKey + '-headers')) {
    const hdr = p.extra_headers && Object.keys(p.extra_headers).length ? JSON.stringify(p.extra_headers, null, 2) : '';
    $('prov-' + stageKey + '-headers').value = hdr;
  }
  if ($('prov-' + stageKey + '-effort')) $('prov-' + stageKey + '-effort').value = p.reasoning_effort || '';
  if ($('prov-' + stageKey + '-timeout')) $('prov-' + stageKey + '-timeout').value = String(p.timeout_sec || 300);
  if ($('prov-' + stageKey + '-test-res')) {
    $('prov-' + stageKey + '-test-res').textContent = '';
    $('prov-' + stageKey + '-test-res').className = 'provider-test-res';
  }
  syncProviderStageVisibility(stageKey);
}

function renderProvidersCard(payload) {
  if (!payload) return;
  lastProvidersPayload = payload;
  renderProviderCliBadges();
  populateProviderPresetSelect('s1');
  populateProviderPresetSelect('s2');
  fillProviderStageForm('s1', payload.stage1);
  fillProviderStageForm('s2', payload.stage2);
  setProvidersDirty(false);
}

function rerenderProvidersCardLabels() {
  renderProviderCliBadges();
  populateProviderPresetSelect('s1');
  populateProviderPresetSelect('s2');
  ['s1', 's2'].forEach(sk => {
    updateProviderStageHints(sk);
    const btn = $('prov-' + sk + '-togglekey');
    const inp = $('prov-' + sk + '-apikey');
    if (btn && inp) {
      btn.textContent = inp.type === 'text' ? _L('隐藏', 'Hide') : _L('显示', 'Show');
    }
  });
  setProvidersDirty(providersDirty);
}

function readProviderStageForm(stageKey) {
  const ptype = $('prov-' + stageKey + '-type') ? $('prov-' + stageKey + '-type').value : 'openai-responses';
  const model = $('prov-' + stageKey + '-model') ? $('prov-' + stageKey + '-model').value.trim() : '';
  const timeoutVal = Number($('prov-' + stageKey + '-timeout') ? $('prov-' + stageKey + '-timeout').value : 300);
  const effort = $('prov-' + stageKey + '-effort') ? $('prov-' + stageKey + '-effort').value : '';
  const out = {
    type: ptype,
    model,
    timeout_sec: timeoutVal,
    reasoning_effort: effort,
  };
  if (isHttpProviderType(ptype)) {
    out.base_url = $('prov-' + stageKey + '-baseurl') ? $('prov-' + stageKey + '-baseurl').value.trim() : '';
    out.api_key_env = $('prov-' + stageKey + '-keyenv') ? $('prov-' + stageKey + '-keyenv').value.trim() : '';
    out.api_key = $('prov-' + stageKey + '-apikey') ? $('prov-' + stageKey + '-apikey').value.trim() : '';
    out.clear_api_key = Boolean(providerClearKeyFlags[stageKey]);
    out.strict_schema = $('prov-' + stageKey + '-strict') ? Boolean($('prov-' + stageKey + '-strict').checked) : true;
    const rawHdr = $('prov-' + stageKey + '-headers') ? $('prov-' + stageKey + '-headers').value.trim() : '';
    if (rawHdr) {
      let parsedHdr;
      try {
        parsedHdr = JSON.parse(rawHdr);
      } catch (e) {
        throw Error(_L(`${stageKey.toUpperCase()} 自定义请求头必须是合法 JSON 对象`, `${stageKey.toUpperCase()} custom headers must be valid JSON`));
      }
      if (!parsedHdr || typeof parsedHdr !== 'object' || Array.isArray(parsedHdr)) {
        throw Error(_L(`${stageKey.toUpperCase()} 自定义请求头必须是 JSON 对象`, `${stageKey.toUpperCase()} custom headers must be a JSON object`));
      }
      out.extra_headers = parsedHdr;
    } else {
      out.extra_headers = {};
    }
  } else {
    out.cli_bin = $('prov-' + stageKey + '-clibin') ? $('prov-' + stageKey + '-clibin').value.trim() : '';
  }
  return out;
}

function applyProviderPreset(stageKey, presetVal) {
  if (!presetVal) return;
  let preset = null;
  if (presetVal.startsWith('builtin:')) {
    const key = presetVal.slice(8);
    const base = BUILTIN_PROVIDER_PRESETS[key];
    const override = lastProvidersPayload && lastProvidersPayload.presets && lastProvidersPayload.presets[key];
    preset = override && typeof override === 'object' ? { ...base, ...override } : base;
  } else if (presetVal.startsWith('user:') && lastProvidersPayload && lastProvidersPayload.presets) {
    preset = lastProvidersPayload.presets[presetVal.slice(5)];
  }
  if (!preset) return;
  const ptype = preset.type || 'openai-responses';
  if ($('prov-' + stageKey + '-type')) $('prov-' + stageKey + '-type').value = ptype;
  if ($('prov-' + stageKey + '-model') && preset.model) $('prov-' + stageKey + '-model').value = preset.model;
  if ($('prov-' + stageKey + '-baseurl')) $('prov-' + stageKey + '-baseurl').value = preset.base_url || (isHttpProviderType(ptype) ? 'https://api.openai.com/v1' : '');
  if ($('prov-' + stageKey + '-keyenv')) $('prov-' + stageKey + '-keyenv').value = preset.api_key_env || (isHttpProviderType(ptype) ? 'OPENAI_API_KEY' : '');
  if ($('prov-' + stageKey + '-clibin')) $('prov-' + stageKey + '-clibin').value = preset.cli_bin || '';
  if ($('prov-' + stageKey + '-effort')) $('prov-' + stageKey + '-effort').value = preset.reasoning_effort || '';
  if ($('prov-' + stageKey + '-strict')) $('prov-' + stageKey + '-strict').checked = preset.strict_schema !== false;
  if ($('prov-' + stageKey + '-headers')) {
    const hdr = preset.extra_headers && Object.keys(preset.extra_headers).length ? JSON.stringify(preset.extra_headers, null, 2) : '';
    $('prov-' + stageKey + '-headers').value = hdr;
  }
  if ($('prov-' + stageKey + '-timeout') && preset.timeout_sec) $('prov-' + stageKey + '-timeout').value = String(preset.timeout_sec);
  if ($('prov-' + stageKey + '-preset')) $('prov-' + stageKey + '-preset').value = '';
  clearProviderTestResult(stageKey);
  syncProviderStageVisibility(stageKey);
  setProvidersDirty(true);
}

async function testProviderStage(stageKey) {
  const btn = $('prov-' + stageKey + '-test');
  const resEl = $('prov-' + stageKey + '-test-res');
  let providerPayload;
  try {
    providerPayload = readProviderStageForm(stageKey);
  } catch (e) {
    if (resEl) {
      resEl.className = 'provider-test-res err';
      resEl.textContent = '✕ ' + (e.message || String(e));
    }
    return;
  }
  if (btn) {
    btn.disabled = true;
    btn.textContent = _L('检测中…', 'Testing…');
  }
  if (resEl) {
    resEl.className = 'provider-test-res';
    resEl.textContent = _L('正在检测（零 Token 消耗）…', 'Probing (zero token cost)…');
  }
  try {
    const r = await api('providers/test', 'POST', {
      stage: stageKey === 's1' ? 'stage1' : 'stage2',
      provider: providerPayload,
    });
    if (resEl) {
      resEl.className = 'provider-test-res ' + (r.ok ? 'ok' : 'err');
      resEl.textContent = (r.ok ? '✓ ' : '✕ ') + (r.detail || (r.ok ? _L('连通正常', 'OK') : _L('检测失败', 'Failed')));
    }
  } catch (e) {
    if (resEl) {
      resEl.className = 'provider-test-res err';
      resEl.textContent = '✕ ' + (e.message || String(e));
    }
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = _L('检测连通性', 'Test Connection');
    }
  }
}

async function saveProvidersForm(e) {
  if (e && typeof e.preventDefault === 'function') e.preventDefault();
  const btn = $('save-providers');
  let stage1, stage2;
  try {
    stage1 = readProviderStageForm('s1');
    stage2 = readProviderStageForm('s2');
  } catch (err) {
    report(err);
    return;
  }
  if (btn) {
    btn.disabled = true;
    btn.textContent = _L('保存中…', 'Saving…');
  }
  try {
    const res = await api('providers', 'PUT', { stage1, stage2 });
    const merged = {
      ...(lastProvidersPayload || {}),
      stage1: res.stage1,
      stage2: res.stage2,
      detected_clis: res.detected_clis || (lastProvidersPayload && lastProvidersPayload.detected_clis) || {},
    };
    renderProvidersCard(merged);
    message(_L('模型驱动配置已保存至 config.json 并立即生效', 'Provider settings saved to config.json and active immediately'));
  } catch (err) {
    report(err);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = _L('保存模型驱动配置', 'Save Provider Settings');
    }
  }
}

if (HAS_DOM) {
  ['s1', 's2'].forEach(sk => {
    const typeEl = $('prov-' + sk + '-type');
    if (typeEl) {
      typeEl.addEventListener('change', () => {
        const ptype = typeEl.value;
        if (isHttpProviderType(ptype)) {
          if ($('prov-' + sk + '-baseurl') && !$('prov-' + sk + '-baseurl').value.trim()) {
            $('prov-' + sk + '-baseurl').value = 'https://api.openai.com/v1';
          }
          if ($('prov-' + sk + '-keyenv') && !$('prov-' + sk + '-keyenv').value.trim()) {
            $('prov-' + sk + '-keyenv').value = 'OPENAI_API_KEY';
          }
        } else if (ptype === 'agy-cli' && $('prov-' + sk + '-timeout') && ($('prov-' + sk + '-timeout').value === '300' || $('prov-' + sk + '-timeout').value === '600')) {
          $('prov-' + sk + '-timeout').value = '1800';
        } else if ((ptype === 'codex-cli' || ptype === 'claude-cli') && $('prov-' + sk + '-timeout') && $('prov-' + sk + '-timeout').value === '300') {
          $('prov-' + sk + '-timeout').value = '600';
        }
        clearProviderTestResult(sk);
        syncProviderStageVisibility(sk);
        setProvidersDirty(true);
      });
    }
    ['model', 'clibin', 'baseurl', 'keyenv', 'apikey', 'strict', 'headers', 'effort', 'timeout'].forEach(field => {
      const el = $('prov-' + sk + '-' + field);
      if (!el) return;
      const ev = (el.tagName === 'SELECT' || el.type === 'checkbox') ? 'change' : 'input';
      el.addEventListener(ev, () => {
        if (field === 'apikey' && el.value.trim()) {
          providerClearKeyFlags[sk] = false;
          updateProviderStageHints(sk);
        }
        if (field === 'keyenv') updateProviderStageHints(sk);
        clearProviderTestResult(sk);
        setProvidersDirty(true);
      });
    });
    const presetEl = $('prov-' + sk + '-preset');
    if (presetEl) {
      presetEl.addEventListener('change', () => applyProviderPreset(sk, presetEl.value));
    }
    const toggleKeyBtn = $('prov-' + sk + '-togglekey');
    if (toggleKeyBtn) {
      toggleKeyBtn.onclick = () => {
        const inp = $('prov-' + sk + '-apikey');
        if (!inp) return;
        const showing = inp.type === 'text';
        inp.type = showing ? 'password' : 'text';
        toggleKeyBtn.setAttribute('aria-pressed', String(!showing));
        toggleKeyBtn.textContent = showing ? _L('显示', 'Show') : _L('隐藏', 'Hide');
      };
    }
    const clearKeyBtn = $('prov-' + sk + '-clearkey');
    if (clearKeyBtn) {
      clearKeyBtn.onclick = () => {
        providerClearKeyFlags[sk] = true;
        if ($('prov-' + sk + '-apikey')) $('prov-' + sk + '-apikey').value = '';
        updateProviderStageHints(sk);
        clearProviderTestResult(sk);
        setProvidersDirty(true);
      };
    }
    const testBtn = $('prov-' + sk + '-test');
    if (testBtn) {
      testBtn.onclick = () => testProviderStage(sk);
    }
  });
  if ($('prov-copy-s1-to-s2')) {
    $('prov-copy-s1-to-s2').onclick = () => {
      try {
        const s1 = readProviderStageForm('s1');
        fillProviderStageForm('s2', {
          ...s1,
          has_api_key: Boolean(s1.api_key),
        });
        if (s1.api_key && $('prov-s2-apikey')) $('prov-s2-apikey').value = s1.api_key;
        setProvidersDirty(true);
        message(_L('已将 Stage-1 配置复制到 Stage-2', 'Copied Stage-1 settings to Stage-2'));
      } catch (e) {
        report(e);
      }
    };
  }
  if ($('providers-card')) {
    $('providers-card').addEventListener('submit', saveProvidersForm);
  }
}

if (HAS_DOM && typeof document.querySelectorAll === 'function') {
  document.querySelectorAll('[data-ui-lang]').forEach(btn => {
    btn.onclick = () => {
      if (typeof globalThis !== 'undefined' && typeof globalThis.setUiLang === 'function') {
        globalThis.setUiLang(btn.dataset.uiLang);
      }
      rerenderActiveUiForLanguage();
    };
  });
}

// Initial boot (guarded for browser environment and VM test harness)
if (HAS_DOM && !(typeof globalThis !== 'undefined' && globalThis.__TRIMEMORY_TEST_NO_BOOT__)) {
  if (typeof globalThis !== 'undefined' && typeof globalThis.applyI18nToDom === 'function') {
    globalThis.applyI18nToDom();
  }
  populateScheduleTimeSelects();
  fill();
  refreshSidebarCounts();
  const bootHashView = (typeof window !== 'undefined' && window.location ? (window.location.hash || '') : '').replace(/^#/, '');
  const bootSavedView = loadSessionState('trimemory_view');
  const bootView = VALID_VIEWS.includes(bootHashView)
    ? bootHashView
    : (VALID_VIEWS.includes(bootSavedView) ? bootSavedView : 'explorer');
  if (bootView !== 'explorer') {
    switchView(bootView);
    loadTree().catch(() => {});
  } else {
    switchView('explorer');
  }
}

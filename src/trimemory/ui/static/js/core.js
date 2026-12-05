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

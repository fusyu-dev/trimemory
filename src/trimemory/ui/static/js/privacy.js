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

if (HAS_DOM) {
  if ($('consolidate-preview')) {
    $('consolidate-preview').onclick = () => triggerConsolidatePreview();
  }
  ['scan', 'consolidate', 'reindex', 'sync'].forEach(id => {
    if (!$(id)) return;
    $(id).onclick = () => {
      const path = id === 'sync' ? 'sync-instructions' : id;
      runAction(path);
    };
  });
}

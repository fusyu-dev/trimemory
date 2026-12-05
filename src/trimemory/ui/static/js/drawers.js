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

if (HAS_DOM) {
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
}

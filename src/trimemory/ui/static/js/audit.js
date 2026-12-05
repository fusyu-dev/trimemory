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

if ($('audit-fix-btn')) {
  $('audit-fix-btn').onclick = () => {
    const includeUnscoped = Boolean($('audit-include-unscoped') && $('audit-include-unscoped').checked);
    runAction('audit-fix', { include_unscoped: includeUnscoped });
  };
}

if (HAS_DOM) {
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

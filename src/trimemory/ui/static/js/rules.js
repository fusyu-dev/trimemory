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

if (HAS_DOM) {
  if ($('rules-view-l0-doc')) {
    $('rules-view-l0-doc').onclick = () => {
      activeTier = 'l0';
      const rv = activeRuleView || 'shared';
      activeL0View = rv.endsWith('_only') ? rv.slice(0, -5) : rv;
      selectedTreeKey = 'l0:doc';
      switchView('explorer');
    };
  }
}

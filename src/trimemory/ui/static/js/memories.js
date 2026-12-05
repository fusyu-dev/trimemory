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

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

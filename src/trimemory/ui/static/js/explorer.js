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
  if ($('tree-jump-search')) {
    $('tree-jump-search').onclick = () => { isCreatingNew = false; switchView('memories'); setTimeout(() => { if ($('q')) $('q').focus(); }, 40); };
  }
  if ($('tree-new-btn')) $('tree-new-btn').onclick = () => startNewMemory('note');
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

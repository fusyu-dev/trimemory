// TriMemory Web UI — Thin Bootstrap Entrypoint (loaded last after i18n.js & js/*.js)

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

// ==================== Stage-1 / Stage-2 LLM Providers Config Panel ====================
let lastProvidersPayload = null;
let providersDirty = false;
const providerClearKeyFlags = { s1: false, s2: false };

const BUILTIN_PROVIDER_PRESETS = {
  agy_cli: { labelEn: 'Antigravity CLI (agy-cli)', labelZh: 'Antigravity CLI (agy-cli)', type: 'agy-cli', model: 'gemini-4-neon-medium', reasoning_effort: 'medium', timeout_sec: 1800 },
  codex_cli: { labelEn: 'Codex CLI (codex-cli)', labelZh: 'Codex CLI (codex-cli)', type: 'codex-cli', model: 'gpt-6.2-sol', timeout_sec: 600 },
  claude_cli: { labelEn: 'Claude Code CLI (claude-cli)', labelZh: 'Claude Code CLI (claude-cli)', type: 'claude-cli', model: 'claude-sonnet-5-5', timeout_sec: 600 },
  openai_responses: { labelEn: 'OpenAI Responses API', labelZh: 'OpenAI Responses 接口', type: 'openai-responses', base_url: 'https://api.openai.com/v1', api_key_env: 'OPENAI_API_KEY', model: 'gpt-6.2-sol', reasoning_effort: '', strict_schema: true, timeout_sec: 300 },
  openai_chat: { labelEn: 'OpenAI Chat API', labelZh: 'OpenAI Chat 接口', type: 'openai-chat', base_url: 'https://api.openai.com/v1', api_key_env: 'OPENAI_API_KEY', model: 'gpt-6-luna', strict_schema: true, timeout_sec: 300 },
};

function isHttpProviderType(t) {
  return t === 'openai-responses' || t === 'openai-chat';
}

function providerModelPlaceholder(ptype, stageKey) {
  if (ptype === 'agy-cli') return stageKey === 's2' ? 'gemini-4-neon-medium' : 'gemini-4-hydrogen-medium';
  if (ptype === 'codex-cli') return 'gpt-6.2-sol';
  if (ptype === 'claude-cli') return 'claude-sonnet-5-5';
  return stageKey === 's2' ? 'gpt-6.2-sol' : 'gpt-6-luna';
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

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

try:
    from tests._sandbox import IsolatedMemoryTestCase, REPO_ROOT
except ImportError:
    from _sandbox import IsolatedMemoryTestCase, REPO_ROOT
from trimemory import cli
from trimemory.config import AppConfig, save_config
from trimemory.models import ConsolidationPatch, MemoryRecord
from trimemory.storage import StateManager, StorageEngine
from trimemory.ui import create_ui_server
from trimemory.ui.server import STATIC_CSS_FILES, STATIC_DIR, STATIC_JS_FILES


def _scan_python39_violations(source: str, rel_path: str) -> list[str]:
    issues: list[str] = []
    if not source.strip():
        return issues

    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError as exc:
        issues.append(f"{rel_path}:{exc.lineno}: SyntaxError under current interpreter: {exc.msg}")
        return issues

    has_future_annotations = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )
    if not has_future_annotations:
        issues.append(f"{rel_path}:1: missing 'from __future__ import annotations'")

    def _contains_bitor(expr: ast.AST) -> bool:
        for sub in ast.walk(expr):
            if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                return True
        return False

    for node in ast.walk(tree):
        node_type = type(node).__name__
        lineno = getattr(node, "lineno", 1)
        if node_type in ("Match", "match_case", "TryStar", "TypeAlias"):
            issues.append(f"{rel_path}:{lineno}: Python 3.10+ AST construct '{node_type}' is forbidden")
        if isinstance(node, ast.ImportFrom) and node.module == "datetime":
            for alias in node.names:
                if alias.name == "UTC":
                    issues.append(f"{rel_path}:{lineno}: 'from datetime import UTC' requires Python 3.11+")
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "UTC"
            and isinstance(node.value, ast.Name)
            and node.value.id == "datetime"
        ):
            issues.append(f"{rel_path}:{lineno}: 'datetime.UTC' requires Python 3.11+; use timezone.utc")
        if isinstance(node, ast.Call):
            func_name = ""
            if isinstance(node.func, ast.Name):
                func_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                func_name = node.func.attr
            if func_name in ("isinstance", "issubclass") and len(node.args) >= 2:
                if _contains_bitor(node.args[1]):
                    issues.append(
                        f"{rel_path}:{lineno}: '{func_name}(..., A | B)' fails at runtime on Python 3.9"
                    )
            if func_name == "zip" and any(kw.arg == "strict" for kw in node.keywords):
                issues.append(f"{rel_path}:{lineno}: 'zip(..., strict=...)' requires Python 3.10+")

    return issues


class Python39AstGateTests(IsolatedMemoryTestCase):
    def test_all_repo_python_files_pass_python39_static_gate(self) -> None:
        py_files = sorted(
            list((REPO_ROOT / "src").rglob("*.py"))
            + list((REPO_ROOT / "tests").rglob("*.py"))
        )
        self.assertGreaterEqual(len(py_files), 30)
        all_violations: list[str] = []
        for path in py_files:
            rel = str(path.relative_to(REPO_ROOT))
            text = path.read_text(encoding="utf-8")
            all_violations.extend(_scan_python39_violations(text, rel))
        self.assertEqual(all_violations, [])

    def test_static_gate_catches_310_and_311_hazards(self) -> None:
        self.assertTrue(_scan_python39_violations("x = 1\n", "no_future.py"))
        self.assertTrue(
            _scan_python39_violations(
                "from __future__ import annotations\nx = isinstance(1, int | str)\n",
                "bitor_isinstance.py",
            )
        )
        self.assertTrue(
            _scan_python39_violations(
                "from __future__ import annotations\nlist(zip([1], [2], strict=True))\n",
                "zip_strict.py",
            )
        )
        self.assertTrue(
            _scan_python39_violations(
                "from __future__ import annotations\nimport datetime\nt = datetime.UTC\n",
                "dt_utc.py",
            )
        )
        self.assertTrue(
            _scan_python39_violations(
                "from __future__ import annotations\nfrom datetime import UTC\n",
                "import_utc.py",
            )
        )


class SandboxIsolationGuardTests(IsolatedMemoryTestCase):
    def test_sandbox_locks_all_four_host_environment_variables(self) -> None:
        for env_key in (
            "HOME",
            "TRIMEMORY_HOME",
            "TRIMEMORY_AGY_BRAIN_DIR",
            "TRIMEMORY_CODEX_HOME",
        ):
            val = Path(os.environ[env_key]).resolve()
            self.assertEqual(os.path.commonpath([str(self.root), str(val)]), str(self.root))
        with self.assertRaises(AssertionError):
            self._assert_inside_sandbox(Path("/tmp/outside-current-sandbox-dir"), "escape-probe")


class CliProgressiveAndGovernanceTests(IsolatedMemoryTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.target_agy = self.root / ".gemini" / "config" / "AGENTS.md"
        self.target_codex = self.root / ".codex" / "AGENTS.md"
        self.target_agy.parent.mkdir(parents=True, exist_ok=True)
        self.target_codex.parent.mkdir(parents=True, exist_ok=True)
        self.target_agy.write_text("# AGY Host\n", encoding="utf-8")
        self.target_codex.write_text("# Codex Host\n", encoding="utf-8")
        self.cfg = AppConfig(instruction_targets=[str(self.target_agy), str(self.target_codex)])
        save_config(self.cfg, self.home)
        self.engine = StorageEngine(memory_home=self.home)
        self.state = StateManager(memory_home=self.home)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["--home", str(self.home), *argv])
        return rc, out.getvalue(), err.getvalue()

    def test_search_compact_locators_and_progressive_show_modes(self) -> None:
        long_md = "\n".join([
            "# NovaProxy 网关排障手册",
            "导语说明。",
            "",
            "## 1. 连接池现象",
            "上游闲置 5s 断连。",
            "",
            "## 2. 根因与修复配置",
            "设置 PROXY_FRESH_CONNECTION_HOSTS 规避 keep-alive 复用导致的 429。",
            "补充验证行 A。",
            "补充验证行 B。",
            "",
            "## 3. 回归核验",
            "全部请求返回 200。",
        ])
        stage1_json = json.dumps({
            "should_retain": True,
            "category": "rollout",
            "title": "NovaProxy 网关排障",
            "slug": "nvx-fresh-conn",
            "rollout_summary": long_md,
            "extracted_tips": ["PROXY_FRESH_CONNECTION_HOSTS 规避闲置断连"],
            "superseded_slugs": ["old-nvx-note"],
        }, ensure_ascii=False)
        self.engine.upsert_record(
            MemoryRecord(
                id="sqlite-only-nvx",
                source_agent="agy",
                slug="nvx-fresh-conn",
                category="rollout",
                title="NovaProxy 网关排障",
                workspace="/repo/novaproxy",
                summary=long_md,
                raw_memory=stage1_json,
                applicability="universal",
            ),
            write_markdown=False,
            mark_consolidated=True,
        )

        # 1. Compact search returns body_chars, body_lines, match_line, match_heading
        rc, out, _ = self._run_cli(["search", "PROXY_FRESH_CONNECTION_HOSTS", "--for-agent", "agy"])
        self.assertEqual(rc, 0)
        hit = json.loads(out)["memories"][0]
        self.assertEqual(hit["id"], "sqlite-only-nvx")
        self.assertEqual(hit["body_chars"], len(long_md))
        self.assertEqual(hit["body_lines"], len(long_md.splitlines()))
        self.assertEqual(hit["match_line"], 8)
        self.assertIn("根因与修复配置", hit["match_heading"])

        # 2. Default show deduplicates rollout_summary inside raw_memory JSON; --raw preserves full JSON
        rc_def, out_def, _ = self._run_cli(["show", "sqlite-only-nvx"])
        self.assertEqual(rc_def, 0)
        rec_def = json.loads(out_def)["record"]
        self.assertEqual(rec_def["summary"], long_md)
        compact_meta = json.loads(rec_def["raw_memory"])
        self.assertNotIn("rollout_summary", compact_meta)
        self.assertEqual(compact_meta["extracted_tips"], ["PROXY_FRESH_CONNECTION_HOSTS 规避闲置断连"])

        rc_raw, out_raw, _ = self._run_cli(["show", "sqlite-only-nvx", "--raw"])
        self.assertEqual(rc_raw, 0)
        self.assertEqual(json.loads(json.loads(out_raw)["record"]["raw_memory"])["rollout_summary"], long_md)

        # 3. --outline returns heading tree without dumping full summary
        rc_out, out_outline, _ = self._run_cli(["show", "sqlite-only-nvx", "--outline"])
        self.assertEqual(rc_out, 0)
        outline_data = json.loads(out_outline)
        self.assertNotIn("summary", outline_data["record"])
        titles = [h["title"] for h in outline_data["headings"]]
        self.assertIn("2. 根因与修复配置", titles)

        # 4. --section slices only the matching section
        rc_sec, out_sec, _ = self._run_cli(["show", "sqlite-only-nvx", "--section", "根因与修复配置"])
        self.assertEqual(rc_sec, 0)
        sec_data = json.loads(out_sec)
        self.assertEqual(sec_data["line_range"], [7, 11])
        self.assertIn("PROXY_FRESH_CONNECTION_HOSTS", sec_data["content"])
        self.assertNotIn("全部请求返回 200", sec_data["content"])

        # 5. --lines and --around -C
        rc_ln, out_ln, _ = self._run_cli(["show", "sqlite-only-nvx", "--lines", "12:13"])
        self.assertEqual(rc_ln, 0)
        self.assertIn("全部请求返回 200", json.loads(out_ln)["content"])

        rc_ar, out_ar, _ = self._run_cli(["show", "sqlite-only-nvx", "--around", "PROXY_FRESH_CONNECTION_HOSTS", "-C", "1"])
        self.assertEqual(rc_ar, 0)
        ar_matches = json.loads(out_ar)["matches"]
        self.assertEqual(len(ar_matches), 1)
        self.assertEqual(ar_matches[0]["start_line"], 7)
        self.assertEqual(ar_matches[0]["end_line"], 9)

        # 6. Error output includes ISO timestamp in both plain and --json modes
        rc_err, _, err_plain = self._run_cli(["show", "sqlite-only-nvx", "--lines", "9:2"])
        self.assertEqual(rc_err, 1)
        self.assertRegex(err_plain.strip(), r"^\[20\d{2}-\d{2}-\d{2}T")
        rc_jerr, _, err_json = self._run_cli(["show", "non-existent", "--json"])
        self.assertEqual(rc_jerr, 1)
        parsed_err = json.loads(err_json)
        self.assertEqual(parsed_err["status"], "error")
        self.assertIn("T", parsed_err["timestamp"])

    def test_status_budgets_audit_extensions_consolidate_eval_and_log_rotation(self) -> None:
        self.engine.apply_consolidation_patch(
            ConsolidationPatch(
                updated_l0_summary="## User preferences\n- 中文沟通\n\n## General Tips\n- 严禁隔离测试 worker\n",
                updated_l1_handbook=(
                    "# Task Group: 记忆中心治理\n"
                    "- [workspace: /repo/trimemory]\n\n"
                    "正文守恒段落。\n\n"
                    "## 关联 L2 档案\n"
                    "- 复盘：`weekly-memory-governance-keep`\n"
                ),
            )
        )
        # Protected linked record vs unlinked legacy noise record
        self.engine.upsert_record(
            MemoryRecord(
                id="gov-keep",
                source_agent="codex",
                slug="weekly-memory-governance-keep",
                category="rollout",
                title="周度治理保留项",
                summary="已被 L1 引用，绝不可归档",
            ),
            write_markdown=False,
            mark_consolidated=True,
        )
        self.engine.upsert_record(
            MemoryRecord(
                id="noise-drop",
                source_agent="codex",
                slug="hello-world-automation-99",
                category="rollout",
                title="测试噪声",
                summary="hello world test",
            ),
            write_markdown=False,
            mark_consolidated=True,
        )

        # Seed session state: one ignored session (must NEVER be deleted) + one old missing skipped session
        with self.state.lock("state"):
            sdata = self.state.load()
            sdata["instruction_sync_pending"] = True
            sdata["conversations"]["codex:keep-ignored"] = {
                "ignored": True,
                "ignore_reason": "cli",
                "source_path": str(self.root / "gone-ignored.jsonl"),
                "last_extracted_mtime": 100.0,
            }
            sdata["conversations"]["codex:stale-skipped"] = {
                "ignored": False,
                "last_result": "skipped",
                "skip_reason": "codex_subagent",
                "source_path": str(self.root / "gone-skipped.jsonl"),
                "last_extracted_mtime": 100.0,
            }
            sdata["conversations"]["codex:legacy-int"] = {
                "ignored": False,
                "last_result": "written",
                "last_extracted_mtime": 1700000000.0,
                "lastExtractedAt": 1700000000,
                "recalled_files": [f"notes/{i}.md" for i in range(210)],
            }
            self.state._save_locked(sdata)
        runs_file = self.home / "sync" / "last_runs.json"
        runs_file.parent.mkdir(parents=True, exist_ok=True)
        runs_file.write_text(
            json.dumps({"scan": [{"status": "ok", "written": 1, "duration_ms": 420}], "consolidate": []}),
            encoding="utf-8",
        )

        # 1. status exposes sync_budgets, instruction_sync_pending, last_runs, and extended health
        rc_st, out_st, _ = self._run_cli(["status"])
        self.assertEqual(rc_st, 0)
        st_payload = json.loads(out_st)
        self.assertTrue(st_payload["instruction_sync_pending"])
        self.assertEqual(len(st_payload["sync_budgets"]), 2)
        self.assertEqual(st_payload["sync_budgets"][0]["max_bytes"], 23000)
        self.assertGreater(st_payload["sync_budgets"][0]["expanded_bytes"], 0)
        self.assertEqual(st_payload["last_runs"]["scan"][0]["written"], 1)
        for h_key in ("hot_unpromoted_total", "hot_unlinked_count", "attachable_unscoped_count", "stale_host_path_count"):
            self.assertIn(h_key, st_payload["health"])

        # 2. audit --purge-noise --prune-state respects L1 reference & ignored=True redlines
        rc_dry, out_dry, _ = self._run_cli(["audit", "--purge-noise", "--prune-state", "--dry-run"])
        self.assertEqual(rc_dry, 0)
        dry_res = json.loads(out_dry)
        self.assertEqual(dry_res["purge_noise"]["archived_noise_count"], 1)
        self.assertEqual(self.engine.get_record("noise-drop").is_active, 1)

        rc_ap, out_ap, _ = self._run_cli(["audit", "--purge-noise", "--prune-state"])
        self.assertEqual(rc_ap, 0)
        self.assertEqual(self.engine.get_record("noise-drop").is_active, 0)
        self.assertEqual(self.engine.get_record("gov-keep").is_active, 1)
        after_conv = self.state.load()["conversations"]
        self.assertIn("codex:keep-ignored", after_conv)
        self.assertTrue(after_conv["codex:keep-ignored"]["ignored"])
        self.assertNotIn("codex:stale-skipped", after_conv)
        self.assertNotIn("lastExtractedAt", after_conv["codex:legacy-int"])
        self.assertGreaterEqual(after_conv["codex:legacy-int"]["last_extracted_mtime"], 1700000001.0)
        self.assertEqual(len(after_conv["codex:legacy-int"]["recalled_files"]), 200)

        # 3. consolidate --dry-run / --compact-group / --max-batches & eval (offline mock provider)
        class _FakeStage2Provider:
            def generate_structured(self, **_kwargs):
                return {
                    "updated_l0_summary": "## User preferences\n- 中文沟通\n\n## General Tips\n- 严禁隔离测试 worker\n",
                    "updated_l0_agy": "",
                    "updated_l0_codex": "",
                    "updated_l1_handbook": (
                        "# Task Group: 记忆中心治理\n"
                        "- [workspace: /repo/trimemory]\n\n"
                        "正文守恒段落。\n\n"
                        "## 关联 L2 档案\n"
                        "- 复盘：`weekly-memory-governance-keep`\n"
                    ),
                    "tips_list": ["严禁隔离测试 worker"],
                    "preferences_list": ["中文沟通"],
                    "host_duplicate_l0_rules": [],
                    "demoted_l0_rules": [],
                    "changelog": "offline dry-run eval check",
                }

        with patch("trimemory.providers.create_provider", return_value=_FakeStage2Provider()):
            rc_cd, out_cd, _ = self._run_cli(["consolidate", "--dry-run"])
            self.assertEqual(rc_cd, 0)
            cd_payload = json.loads(out_cd)
            self.assertEqual(cd_payload["status"], "dry_run")
            self.assertIn("timestamp", cd_payload)

            rc_ev, out_ev, _ = self._run_cli(["eval", "--sample-limit", "2"])
            self.assertEqual(rc_ev, 0)
            ev_payload = json.loads(out_ev)
            self.assertTrue(ev_payload["gate_passed"])

        captured_kwargs: dict[str, object] = {}

        def fake_consolidate(**kwargs):
            captured_kwargs.update(kwargs)
            return {"status": "ok", "processed_count": 0}

        with patch("trimemory.pipelines.run_consolidate", side_effect=fake_consolidate):
            rc_cg, out_cg, _ = self._run_cli(
                ["consolidate", "--compact-group", "记忆中心治理", "--max-batches", "5"]
            )
        self.assertEqual(rc_cg, 0)
        self.assertEqual(captured_kwargs.get("compact_group"), "记忆中心治理")
        self.assertEqual(captured_kwargs.get("max_batches"), 5)
        self.assertIn("timestamp", json.loads(out_cg))

        # 4. Copy-truncate log rotation keeps open file descriptors valid
        log_file = self.home / "sync" / "logs" / "ui.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("a", encoding="utf-8") as open_fd:
            open_fd.write("X" * (1_048_576 + 128))
            open_fd.flush()
            self.assertTrue(cli._rotate_log_file(log_file, max_bytes=1_048_576))
            self.assertTrue(log_file.with_name("ui.log.1").is_file())
            self.assertEqual(log_file.stat().st_size, 0)
            open_fd.write("post-rotate\n")
            open_fd.flush()
        self.assertIn("post-rotate", log_file.read_text(encoding="utf-8"))


class WebUiGovernanceAndVmContractTests(IsolatedMemoryTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.target_agy = self.root / ".gemini" / "config" / "AGENTS.md"
        self.target_agy.parent.mkdir(parents=True, exist_ok=True)
        self.target_agy.write_text("# Host Rules\n", encoding="utf-8")
        self.cfg = AppConfig(instruction_targets=[str(self.target_agy)])
        save_config(self.cfg, self.home)
        self.engine = StorageEngine(memory_home=self.home)
        self.state = StateManager(memory_home=self.home)

    def test_static_dom_ids_100_percent_present_and_dark_light_css_variables(self) -> None:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        js = "\n".join(
            (STATIC_DIR / rel).read_text(encoding="utf-8")
            for rel in STATIC_JS_FILES
            if rel != "i18n.js"
        )
        css = "\n".join(
            (STATIC_DIR / rel).read_text(encoding="utf-8")
            for rel in STATIC_CSS_FILES
        )

        html_ids = set(re.findall(r'\bid=["\']([^"\']+)["\']', html))
        js_static_ids = set(re.findall(r'\$\(\s*["\']([^"\']+)["\']\s*\)', js))
        self.assertGreaterEqual(len(js_static_ids), 100)
        self.assertEqual(sorted(js_static_ids - html_ids), [])

        self.assertIn("@media (prefers-color-scheme: dark)", css)
        for var_name in ("--diff-add-bg", "--diff-del-bg", "--amber-ink", "--danger", "--emerald-ink"):
            self.assertGreaterEqual(css.count(var_name), 2, f"{var_name} must be defined for light & dark")

    @unittest.skipUnless(shutil.which("node"), "Node.js required for VM UI verification")
    def test_app_js_vm_headless_guard_and_governance_renderers(self) -> None:
        js_paths = [STATIC_DIR / rel for rel in STATIC_JS_FILES]
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const jsFiles = process.argv.slice(1).map(p => [path.basename(p), fs.readFileSync(p, 'utf8')]);
const appOnlyFiles = jsFiles.filter(([name]) => name !== 'i18n.js');

// A. Pure headless load with NO document / NO window must not throw (both without and with i18n.js)
const bareNoI18nCtx = { console, setTimeout, clearTimeout, Promise };
vm.createContext(bareNoI18nCtx);
for (const [filename, code] of appOnlyFiles) {
  vm.runInContext(code, bareNoI18nCtx, { filename });
}
const bareCtx = { console, setTimeout, clearTimeout, Promise };
vm.createContext(bareCtx);
for (const [filename, code] of jsFiles) {
  vm.runInContext(code, bareCtx, { filename });
}

// B. Full workbench VM verification: budgets, failed sessions, audit governance, and diff rendering (EN + ZH)
const elements = new Map();
function makeEl(id) {
  return {
    id, value: '', innerHTML: '', textContent: '', hidden: false, disabled: false,
    checked: false, style: {}, dataset: {},
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener() {},
    querySelectorAll: () => [],
    querySelector: () => null,
  };
}
const docStub = {
  documentElement: { lang: 'en' },
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, makeEl(id));
    return elements.get(id);
  },
  querySelectorAll: () => [],
  querySelector: () => null,
  addEventListener() {},
};
const store = {};
const uiCtx = {
  __TRIMEMORY_TEST_NO_BOOT__: true,
  document: docStub,
  localStorage: { getItem: k => store[k] || null, setItem: (k, v) => { store[k] = String(v); } },
  window: { location: { hash: '' }, history: { replaceState() {} }, addEventListener() {} },
  CSS: { escape: s => s },
  fetch: async () => ({ ok: true, json: async () => ({}) }),
  setTimeout, clearTimeout, Promise, URLSearchParams, console, assert, elements,
};
uiCtx.globalThis = uiCtx;
vm.createContext(uiCtx);
for (const [filename, code] of jsFiles) {
  vm.runInContext(code, uiCtx, { filename });
}
vm.runInContext(String.raw`
;globalThis.__verifyWorkbench = () => {
  const budgetPayload = {
    instruction_sync_pending: true,
    sync_budgets: [
      { target: '/Users/u/.gemini/config/AGENTS.md', view: 'agy', expanded_bytes: 19801, max_bytes: 23000, usage_ratio: 0.8609, compacted: false, status: 'unchanged' },
      { target: '/Users/u/.codex/AGENTS.md', view: 'codex', expanded_bytes: 22100, max_bytes: 23000, usage_ratio: 0.9608, compacted: true, status: 'unchanged' },
    ],
  };
  // 1a. English default checks
  renderSyncBudgetStrip('rules-budget-strip', budgetPayload);
  const stripEn = $('rules-budget-strip').innerHTML;
  assert.equal($('rules-budget-strip').hidden, false);
  assert.match(stripEn, /19\.8 KB \/ 23\.0 KB \(86\.1%\)/);
  assert.match(stripEn, /budget-card warn/);
  assert.match(stripEn, /budget-card crit/);
  assert.match(stripEn, /Compacted Inline/);
  assert.match(stripEn, /Pending host instruction sync retry/);

  // 1b. Switch to Chinese live and verify localized strings
  setUiLang('zh');
  renderSyncBudgetStrip('rules-budget-strip', budgetPayload);
  const stripHtml = $('rules-budget-strip').innerHTML;
  assert.match(stripHtml, /已回退精简内联/);
  assert.match(stripHtml, /存在挂起的全局指令同步重试/);

  // 2. Session list failed backoff pill & enum labels (no false green pill)
  allSessions = [
    { session_key: 'agy:fail-1', source_agent: 'agy', ignored: false, last_result: 'failed', scan_failure_count: 3, scan_retry_after: 1800000000, last_error: 'Provider CLI timed out <tag>' },
    { session_key: 'codex:auto-1', source_agent: 'codex', ignored: false, skip_reason: 'codex_automation', last_result: 'skipped' },
    { session_key: 'codex:noop-1', source_agent: 'codex', ignored: false, last_result: 'skipped_not_retained' },
    { session_key: 'codex:legacy-ign', source_agent: 'codex', ignored: true, ignore_reason: 'marker', last_result: 'ignored' },
  ];
  sessionFilter = 'all';
  renderSessionsList();
  const sessHtml = $('sessions').innerHTML;
  assert.equal($('session-tab-failed').textContent, '失败退避 (1)');
  assert.match(sessHtml, /status-error">失败退避 · 3次/);
  assert.match(sessHtml, /Provider CLI timed out &lt;tag&gt;/);
  assert.match(sessHtml, /Codex 自动化任务（自动跳过）/);
  assert.match(sessHtml, /无留存价值跳过/);
  assert.match(sessHtml, /消息含 #nomem 隐私标记/);
  assert.doesNotMatch(sessHtml, />marker</);

  sessionFilter = 'normal';
  renderSessionsList();
  assert.doesNotMatch($('sessions').innerHTML, /agy:fail-1/);

  // 3. Audit card hot_unlinked, hot_runbook_candidates, orphan attach selector, cold filter, and drift hints
  activeGroupTitles = ['NovaProxy 网关', '记忆中心治理'];
  renderAuditCard({
    healthy: true,
    dangling_l0_groups: [], dangling_l0_files: [], dangling_l1_refs: [],
    attachable_orphan_count: 0,
    attachable_unscoped_count: 2,
    orphan_project_count: 1,
    orphan_records: [{ id: 'orp-1', title: '灰区排障记录', workspace_group_hint: '记忆中心治理' }],
    bloated_groups: [],
    hot_unlinked: [{ id: 'hu-1', title: '未入册高频笔记', recall_count: 11 }],
    hot_runbook_candidates: [{ id: 'hr-1', title: '候选运维手册', recall_count: 6 }],
    hot_unpromoted_total: 4,
    stale_host_paths: ['/Applications/RemovedApp.app'],
    stale_temporal_notes: ['截至 2026-10 待实测'],
    top_recalled: [],
  }, { total_recalls: 25, recalled_count: 5, cold_l2_count: 53 });
  const auditHtml = $('audit-summary-body').innerHTML;
  assert.equal($('audit-unscoped-wrap').hidden, false);
  assert.match(auditHtml, /data-orphan-attach="orp-1"/);
  assert.match(auditHtml, /高热未入册孤岛 \(1\)/);
  assert.match(auditHtml, /高频晋升候选 \(4\)/);
  assert.match(auditHtml, /30天冷档案 53 篇/);
  assert.match(auditHtml, /RemovedApp\.app/);

  // 4. Unified diff viewer renders add/del/hunk lines cleanly
  const diffHtml = renderDiffViewerHtml('--- a/MEMORY.md\n+++ b/MEMORY.md\n@@ -1,2 +1,2 @@\n-old line\n+new <escaped> line');
  assert.match(diffHtml, /diff-hunk/);
  assert.match(diffHtml, /diff-del.*-old line/);
  assert.match(diffHtml, /diff-add.*\+new &lt;escaped&gt; line/);
};`, uiCtx, { filename: 'verify-workbench.js' });
uiCtx.__verifyWorkbench();
"""
        proc = subprocess.run([shutil.which("node"), "-e", script, *[str(p) for p in js_paths]], capture_output=True, text=True, timeout=8)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_http_history_diff_orphan_attach_and_cold_archive_beyond_100(self) -> None:
        # Apply two consolidation patches so index/.backups/ has snapshots and diffs
        self.engine.apply_consolidation_patch(
            ConsolidationPatch(
                updated_l0_summary="## General Tips\n- 第一版规则\n",
                updated_l1_handbook="# Task Group: 核心网关\n\n初始章节正文内容足够长以通过守恒校验。\n\n## 关联 L2 档案\n",
                changelog="首次建档",
            )
        )
        time.sleep(0.01)
        self.engine.apply_consolidation_patch(
            ConsolidationPatch(
                updated_l0_summary="## General Tips\n- 第一版规则\n- 新增第二版规则\n",
                updated_l1_handbook=(
                    "# Task Group: 核心网关\n\n"
                    "初始章节正文内容足够长以通过守恒校验。\n补充新增排障结论段落。\n\n"
                    "## 关联 L2 档案\n"
                ),
                changelog="归并新增网关排障结论",
                processed_ids=["rec-new"],
            )
        )

        # Insert 1 old cold record (created 45 days ago, recall_count=0) + 105 newer records
        now = int(time.time())
        cold_rec = self.engine.upsert_record(
            MemoryRecord(
                id="cold-beyond-100",
                source_agent="agy",
                slug="cold-beyond-100",
                category="note",
                title="早期零召回冷笔记",
                summary="四十多天前写入且从未召回",
                created_at=now - 45 * 86400,
                updated_at=now - 45 * 86400,
            ),
            write_markdown=False,
            mark_consolidated=True,
        )
        orphan_rec = self.engine.upsert_record(
            MemoryRecord(
                id="orphan-to-attach",
                source_agent="codex",
                slug="orphan-to-attach",
                category="troubleshooting",
                title="待手动挂载的网关排障记录",
                workspace="/repo/gateway",
                summary="详细排障步骤",
                created_at=now,
                updated_at=now + 200,
            ),
            mark_consolidated=True,
        )
        for i in range(105):
            self.engine.upsert_record(
                MemoryRecord(
                    id=f"recent-{i}",
                    source_agent="codex",
                    slug=f"recent-{i}",
                    category="rollout",
                    title=f"近期活跃复盘 {i}",
                    summary="recent content",
                    created_at=now - 100,
                    updated_at=now + i,
                    recall_count=1,
                ),
                write_markdown=False,
                mark_consolidated=True,
            )

        server = create_ui_server(memory_home=self.home, port=0, config=self.cfg)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=3)))
        base = f"http://127.0.0.1:{port}"

        def request(path: str, method: str = "GET", body: dict | None = None, headers: dict | None = None) -> dict:
            raw = json.dumps(body).encode("utf-8") if body is not None else None
            hdrs = {"Host": f"127.0.0.1:{port}", **(headers or {})}
            if raw is not None:
                hdrs["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=raw, method=method, headers=hdrs)
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        # 1. /api/stats exposes sync_budgets & last_runs
        stats_res = request("/api/stats")
        self.assertEqual(len(stats_res["sync_budgets"]), 1)
        self.assertIn("last_runs", stats_res)

        # 2. /api/history returns consolidation changelog, snapshots, and unified diffs
        hist = request("/api/history")
        self.assertEqual(hist["consolidation"]["changelog"], "归并新增网关排障结论")
        self.assertGreaterEqual(len(hist["snapshots"]), 2)
        self.assertIn("+补充新增排障结论段落。", hist["l1_diff"])
        self.assertIn("+- 新增第二版规则", hist["l0_diff"])
        self.assertGreaterEqual(hist["l1_stats"]["added"], 1)
        older_stamp = hist["snapshots"][1]["stamp"]
        hist_old = request(f"/api/history?stamp={older_stamp}")
        self.assertEqual(hist_old["selected_stamp"], older_stamp)

        # 3. Default /api/memories caps at 100, while ?cold_only=1 finds cold record beyond rank 100
        default_list = request("/api/memories")["memories"]
        self.assertEqual(len(default_list), 100)
        self.assertNotIn(cold_rec.id, [m["id"] for m in default_list])
        cold_list = request("/api/memories?cold_only=1")["memories"]
        self.assertEqual([m["id"] for m in cold_list], [cold_rec.id])

        # 4. POST /api/memories/<id>/attach enforces Origin check, rejects task_group, and attaches L2 idempotently
        with self.assertRaises(urllib.error.HTTPError) as bad_origin:
            request(f"/api/memories/{orphan_rec.id}/attach", "POST", {"group_title": "核心网关"}, {"Origin": "https://evil.test"})
        self.assertEqual(bad_origin.exception.code, 403)
        bad_origin.exception.close()

        attach_1 = request(
            f"/api/memories/{orphan_rec.id}/attach",
            "POST",
            {"group_title": "核心网关"},
            {"Origin": base},
        )
        self.assertEqual(attach_1["status"], "ok")
        self.assertTrue(attach_1["attached"])
        self.assertIn(orphan_rec.source_file, self.engine.read_l1_handbook())

        # Second attach is idempotent
        attach_2 = request(
            f"/api/memories/{orphan_rec.id}/attach",
            "POST",
            {"group_title": "核心网关"},
            {"Origin": base},
        )
        self.assertFalse(attach_2["attached"])

        # Attempting to attach a task_group record itself is rejected with 400
        tg_id = next(r.id for r in self.engine.list_records(category="task_group"))
        with self.assertRaises(urllib.error.HTTPError) as bad_cat:
            request(f"/api/memories/{tg_id}/attach", "POST", {"group_title": "核心网关"}, {"Origin": base})
        self.assertEqual(bad_cat.exception.code, 400)
        bad_cat.exception.close()

    def test_cross_branch_passthrough_when_storage_and_pipeline_methods_exist(self) -> None:
        import types

        rec = self.engine.upsert_record(
            MemoryRecord(
                id="passthrough-rec",
                source_agent="agy",
                slug="passthrough-rec",
                category="note",
                title="直通验证笔记",
                summary="body",
            )
        )
        with patch.object(
            StorageEngine,
            "format_record_view",
            create=True,
            return_value={"id": rec.id, "headings": [{"level": 1, "title": "Native", "start_line": 1, "end_line": 1}]},
        ) as mock_fmt:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli.main(["--home", str(self.home), "show", rec.id, "--outline"])
            self.assertEqual(rc, 0)
            mock_fmt.assert_called_once()
            self.assertEqual(json.loads(out.getvalue())["headings"][0]["title"], "Native")

        fake_eval_mod = types.ModuleType("trimemory.eval_harness")
        fake_eval_mod.run_offline_eval = lambda cfg, *, memory_home=None, backup_stamp=None, sample_limit=3, **_kw: {
            "status": "ok",
            "source": "native_eval_harness",
            "memory_home": str(memory_home) if memory_home else "",
            "backup_stamp": backup_stamp,
            "sample_limit": sample_limit,
            "gate_passed": True,
        }
        with patch.dict("sys.modules", {"trimemory.eval_harness": fake_eval_mod}):
            out_ev = io.StringIO()
            with contextlib.redirect_stdout(out_ev):
                rc_ev = cli.main(["--home", str(self.home), "eval", "--backup-stamp", "12345", "--sample-limit", "4"])
            self.assertEqual(rc_ev, 0)
            ev_res = json.loads(out_ev.getvalue())
            self.assertEqual(ev_res["source"], "native_eval_harness")
            self.assertEqual(ev_res["backup_stamp"], "12345")
            self.assertEqual(ev_res["sample_limit"], 4)


if __name__ == "__main__":
    unittest.main()

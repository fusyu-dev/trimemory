from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from tests._sandbox import IsolatedMemoryTestCase
from trimemory.config import AppConfig, load_config, normalize_language, save_config
from trimemory.hierarchy import L2RefItem, append_items_to_group_refs, parse_l1_groups
from trimemory.models import CanonicalSession, CanonicalTurn, ConsolidationPatch, MemoryRecord
from trimemory.storage import StorageEngine
from trimemory.strategies import get_strategy
from trimemory.ui.server import STATIC_DIR

REPO_ROOT = Path(__file__).resolve().parents[1]


class BilingualAndOpenSourceTests(IsolatedMemoryTestCase):
    TEMP_PREFIX = "trimemory-bilingual-oss-"

    def test_language_normalization_env_and_persistence(self) -> None:
        self.assertEqual(normalize_language("auto"), "auto")
        self.assertEqual(normalize_language("EN-US"), "en")
        self.assertEqual(normalize_language("zh-Hans"), "zh")
        self.assertEqual(normalize_language("fr-FR"), "auto")

        with patch.dict(os.environ, {"TRIMEMORY_LANGUAGE": "en"}):
            cfg = AppConfig()
            self.assertEqual(cfg.language, "en")
        cfg = AppConfig(language="zh")
        save_config(cfg, self.home)
        reloaded = load_config(self.home)
        self.assertEqual(reloaded.language, "zh")

    def test_strategy_prompts_switch_across_auto_en_and_zh(self) -> None:
        strategy = get_strategy("three_tier")
        session = CanonicalSession(
            "agy:lang", "agy", "lang", "/repo/demo", "/tmp/lang.jsonl", 1.0,
            [CanonicalTurn("Diagnose latency", "Fixed pool reuse")],
        )
        rec = MemoryRecord(
            id="rec-1", slug="pool-reuse", source_agent="agy", category="rollout",
            title="Pool reuse fix", workspace="/repo/demo", summary="Fixed pool reuse.", recall_count=6,
        )

        # auto (English system prompt matching session language)
        strategy.set_language("auto")
        self.assertIn("primary language of the session", strategy.build_stage1_request(session).system_prompt)
        self.assertIn("same language as the user instruction", strategy.build_active_remember_request("remember").system_prompt)
        self.assertIn("primary language of the source records", strategy.build_runbook_promotion_request([rec]).system_prompt)

        # en (explicit English output)
        strategy.set_language("en")
        self.assertIn("Write titles, summaries, and extracted rules in English.", strategy.build_stage1_request(session).system_prompt)
        self.assertIn("Write titles, summaries, and extracted rules in English.", strategy.build_active_remember_request("remember").system_prompt)
        self.assertIn("Write the runbook in English.", strategy.build_runbook_promotion_request([rec]).system_prompt)

        # zh (Simplified Chinese prompts)
        strategy.set_language("zh")
        self.assertIn("第一关", strategy.build_stage1_request(session).system_prompt)
        self.assertIn("用户指令：", strategy.build_active_remember_request("记住").user_prompt)
        self.assertIn("待晋升的高频源记录", strategy.build_runbook_promotion_request([rec]).user_prompt)

        seen_prompts: list[str] = []

        class InspectProvider:
            def generate_structured(self, **kwargs):
                seen_prompts.append(kwargs["system_prompt"])
                return {
                    "updated_l0_summary": "## User preferences\n\n## General Tips\n",
                    "updated_l0_agy": "## User preferences\n\n## General Tips\n",
                    "updated_l0_codex": "## User preferences\n\n## General Tips\n",
                    "updated_l1_handbook": "",
                    "tips_list": [],
                    "preferences_list": [],
                    "host_duplicate_l0_rules": [],
                    "demoted_l0_rules": [],
                    "changelog": "ok",
                }

        for lang_code, expected_marker in (("auto", "Gate 1"), ("en", "in English."), ("zh", "第一关：")):
            strategy.set_language(lang_code)
            strategy.run_consolidation(
                provider=InspectProvider(),
                dirty_records=[],
                current_l0_summary="## User preferences\n\n## General Tips\n",
                current_l1_handbook="# Task Group: Demo\n\nBody.\n\n## Linked L2 Records\n",
            )
            self.assertIn(expected_marker, seen_prompts[-1])
        strategy.set_language("auto")

    def test_english_linked_l2_records_parse_append_and_audit(self) -> None:
        engine = StorageEngine(self.home)
        rb = engine.upsert_record(
            MemoryRecord(
                id="rb-1", slug="deploy-steps", source_agent="manual", category="runbook",
                title="Deploy Steps", workspace="/repo/api", summary="Deploy steps.",
            ),
            mark_consolidated=True,
        )
        note = engine.upsert_record(
            MemoryRecord(
                id="note-1", slug="cache-note", source_agent="agy", category="note",
                title="Cache Note", workspace="/repo/api", summary="Cache note.",
            ),
            mark_consolidated=True,
        )
        db_only = engine.upsert_record(
            MemoryRecord(
                id="db-only-1", slug="api-timeout", source_agent="codex", category="rollout",
                title="API Timeout", workspace="/repo/api", summary="API timeout diagnosis.",
            ),
            write_markdown=False,
            mark_consolidated=True,
        )

        handbook = (
            "# Task Group: API Service\n"
            "[workspace: /repo/api]\n\n"
            "Service architecture and timeout invariants.\n\n"
            "## Linked L2 Records\n"
            f"- Runbooks: `{rb.source_file}`\n"
        )
        updated = append_items_to_group_refs(
            handbook,
            {
                "API Service": [
                    L2RefItem(rb.source_file),
                    L2RefItem(note.source_file),
                    L2RefItem(db_only.slug, db_only.id),
                ]
            },
        )
        self.assertIn(f"- Notes & rollouts: `{note.source_file}`", updated)
        self.assertIn(f'- SQLite records (read with `trimemory show "<id-or-slug>"`): `{db_only.slug}` (`{db_only.id}`)', updated)
        # Idempotent second pass
        self.assertEqual(
            append_items_to_group_refs(updated, {"API Service": [L2RefItem(note.source_file), L2RefItem(db_only.slug, db_only.id)]}),
            updated,
        )

        groups = parse_l1_groups(updated)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].title, "API Service")
        self.assertIn(note.source_file, groups[0].ref_body)

        l0 = (
            "## User preferences\n\n## General Tips\n\n## What's in Memory\n"
            "### API Service (`/repo/api`)\n"
            "- L1 `MEMORY.md` → `# Task Group: API Service`\n"
        )
        engine.apply_consolidation_patch(
            ConsolidationPatch(updated_l0_summary=l0, updated_l1_handbook=updated),
            allow_shrink=True,
        )
        audit = engine.audit_hierarchy()
        self.assertTrue(audit["healthy"], audit)
        self.assertEqual(audit["orphan_project_count"], 0)
        self.assertEqual(audit["dangling_l1_refs"], [])

    def test_all_src_modules_pass_python39_ast_gate(self) -> None:
        src_files = sorted((REPO_ROOT / "src" / "trimemory").rglob("*.py"))
        self.assertGreaterEqual(len(src_files), 20)
        for py_file in src_files:
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_file))
            has_future = any(
                isinstance(node, ast.ImportFrom)
                and node.module == "__future__"
                and any(alias.name == "annotations" for alias in node.names)
                for node in tree.body
            )
            self.assertTrue(has_future, f"Missing `from __future__ import annotations` in {py_file}")
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("isinstance", "issubclass"):
                    if len(node.args) >= 2 and isinstance(node.args[1], ast.BinOp) and isinstance(node.args[1].op, ast.BitOr):
                        self.fail(f"Python 3.10+ union in isinstance/issubclass in {py_file}")

    @unittest.skipUnless(shutil.which("node"), "Node.js required for i18n dictionary validation")
    def test_i18n_dictionary_covers_every_html_key_in_both_en_and_zh(self) -> None:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        html_keys = sorted(set(re.findall(r'data-i18n(?:-(?:html|title|placeholder))?="([^"]+)"', html)))
        self.assertGreaterEqual(len(html_keys), 70)

        script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const i18nCode = fs.readFileSync(process.argv[1], 'utf8');
const htmlKeys = JSON.parse(process.argv[2]);
const ctx = { window: {}, document: { documentElement: { lang: 'en' } } };
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(i18nCode, ctx, { filename: 'i18n.js' });
const dict = ctx.__TRIMEMORY_I18N__.DICT;
assert.ok(dict.en && dict.zh, 'Both en and zh dicts must exist');
const missingEn = htmlKeys.filter(k => typeof dict.en[k] !== 'string');
const missingZh = htmlKeys.filter(k => typeof dict.zh[k] !== 'string');
assert.deepEqual(missingEn, [], 'Missing EN keys: ' + missingEn.join(', '));
assert.deepEqual(missingZh, [], 'Missing ZH keys: ' + missingZh.join(', '));
const enOnly = Object.keys(dict.en).filter(k => !(k in dict.zh));
const zhOnly = Object.keys(dict.zh).filter(k => !(k in dict.en));
assert.deepEqual(enOnly, [], 'Keys in EN only: ' + enOnly.join(', '));
assert.deepEqual(zhOnly, [], 'Keys in ZH only: ' + zhOnly.join(', '));
"""
        proc = subprocess.run(
            [shutil.which("node"), "-e", script, str(STATIC_DIR / "i18n.js"), json.dumps(html_keys)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_oss_packaging_and_cli_entry_points(self) -> None:
        for rel in (
            "LICENSE",
            "pyproject.toml",
            "config.example.json",
            "README.md",
            "README.zh-CN.md",
            "SECURITY.md",
            "CONTRIBUTING.md",
            "docs/ARCHITECTURE.md",
            "docs/ARCHITECTURE.zh-CN.md",
            "docs/DESIGN.md",
            "docs/DESIGN.zh-CN.md",
            "docs/MIGRATION.md",
            "skills/trimemory/SKILL.md",
            "skills/trimemory/SKILL.zh-CN.md",
        ):
            self.assertTrue((REPO_ROOT / rel).is_file(), f"Missing OSS deliverable: {rel}")

        cfg_example = json.loads((REPO_ROOT / "config.example.json").read_text(encoding="utf-8"))
        parsed = AppConfig.from_dict(cfg_example)
        self.assertEqual(parsed.language, "auto")
        self.assertEqual(parsed.stage1_provider.type, "openai-responses")

        env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src"), PYTHONDONTWRITEBYTECODE="1")
        for cmd in ([sys.executable, "-m", "trimemory.cli", "--help"], [sys.executable, str(REPO_ROOT / "bin/trimemory"), "--help"]):
            res = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("TriMemory", res.stdout)


if __name__ == "__main__":
    unittest.main()

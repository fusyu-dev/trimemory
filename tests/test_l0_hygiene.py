from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from trimemory.config import AppConfig, save_config
from trimemory.models import CanonicalSession, CanonicalTurn, ConsolidationPatch, MemoryRecord, ProviderError
from trimemory.pipelines import run_consolidate, run_remember, run_scan
from trimemory.rules import bullet_key, classify_l0_rule_priority, extract_static_host_rules
from trimemory.storage import StorageEngine
from trimemory.strategies.three_tier import CONSOLIDATION_SCHEMA, ThreeTierStrategy
from trimemory.sync_targets import _select_tail_blocks


FLASH_STATIC = ('For fast, batch, or straightforward built-in subagent tasks (`invoke_subagent`, '
                'e.g., parallel read-only lookups, log/config extraction, or mechanical edits), '
                'Gemini 3.8 Flash (`Model: "flash"`) is recommended for concurrency speed '
                '(avoid `"flash_lite"` unless explicitly requested).')
FLASH_RULE = ('在 Antigravity 客户端调用内置子代理（invoke_subagent）时，针对快速、批量或简单直接的任务'
              '（如多目录只读检索、日志/配置提取、机械式格式整理等），推荐使用 Gemini 3.8 Flash'
              '（Model: "flash"）以提升并发速度；除明确指定外仍避免使用 "flash_lite"；复杂实现或深度推理排查任务'
              '保持继承主模型（Model: "inherit"）。')
AUTOMATION_STATIC = ('After frontend HTML/CSS/JS changes, use `playwriter` or `agent-desktop` to inspect '
                     'real DOM rendering and console logs; backend JSON checks alone are insufficient.')
AUTOMATION_RULE = ('Antigravity 桌面与浏览器自动化：网页与已登录 Chrome 统一使用 `playwriter`'
                   '（通过已连接扩展在独立 `--tab-group` 会话中操作，严禁调用 `browser.close()` / '
                   '`context.close()` 关闭用户主浏览器，结束后仅关闭自建标签页并删除临时会话）；'
                   'macOS 原生窗口与菜单栏使用 `agent-desktop` 默认无焦点 AX 快照。')


class L0Sandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="trimemory-l0-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "memory"
        env = patch.dict(os.environ, {
            "HOME": str(self.root), "TRIMEMORY_HOME": str(self.home),
            "TRIMEMORY_AGY_BRAIN_DIR": str(self.root / "sessions-agy"),
            "TRIMEMORY_CODEX_HOME": str(self.root / "sessions-codex"),
            "TRIMEMORY_INTERNAL": "0", "AGY_MEMORY_INTERNAL": "0",
        })
        env.start()
        self.addCleanup(env.stop)
        self.target = self.root / "host-AGENTS.md"
        self.target.write_text("# Host rules\n- " + FLASH_STATIC + "\n- " + AUTOMATION_STATIC + "\n", encoding="utf-8")
        self.cfg = AppConfig(instruction_targets=[str(self.target)])
        self.cfg.ingest.idle_seconds = 0
        save_config(self.cfg, self.home)
        self.engine = StorageEngine(memory_home=self.home)


class StaticHostRuleTests(L0Sandbox):
    def test_extraction_excludes_managed_and_fenced_content_and_preserves_nested_rules(self):
        self.target.write_text(
            "# Host\n- Parent rule\n  continued text\n\n  second paragraph\n  * Nested rule\n    continuation\n"
            "\n```markdown\n- Fenced example\n```\n"
            "~~~\n- Also fenced\n~~~\n"
            "<!-- BEGIN TRIMEMORY -->\n- Managed duplicate\n<!-- END TRIMEMORY -->\n"
            "* Last rule\n", encoding="utf-8")
        self.assertEqual(extract_static_host_rules((str(self.target), str(self.root / "missing"))),
                         ["Parent rule\ncontinued text\n\nsecond paragraph", "Nested rule\ncontinuation", "Last rule"])

    def test_stage1_prompts_and_parser_preserve_llm_semantic_decisions(self):
        strategy = ThreeTierStrategy()
        strategy.set_host_static_rules([FLASH_STATIC], ["保留已有 L0"])
        session = CanonicalSession("agy:sandbox", "agy", "sandbox", "", "", 0)
        for request in (strategy.build_stage1_request(session), strategy.build_active_remember_request("记住")):
            self.assertIn(FLASH_STATIC, request.user_prompt)
            self.assertIn("保留已有 L0", request.user_prompt)
            self.assertIn("cross-language English/Chinese", request.system_prompt)
            self.assertIn("should_retain", request.user_prompt)
        strategy.set_language("zh")
        for request in (strategy.build_stage1_request(session), strategy.build_active_remember_request("记住")):
            self.assertIn("中英文跨语种语义等价或近似规则", request.system_prompt)
            self.assertIn("should_retain 设为 false", request.user_prompt)
        strategy.set_language("auto")
        raw = {"should_retain": True, "category": "tip", "scope": "global", "title": "Rule",
               "slug": "rule", "rollout_summary": "Verified finding", "extracted_tips": [FLASH_RULE]}
        # Even bilingual overlap is not interpreted by Python; extraction trusts the LLM.
        self.assertEqual(strategy.parse_stage1_result(raw).extracted_tips, [FLASH_RULE])
        self.assertFalse(strategy.parse_stage1_result({"should_retain": False}).should_retain)

    def test_existing_only_context_is_injected_without_host_static_rules(self):
        strategy = ThreeTierStrategy()
        strategy.set_host_static_rules(None, ["已有全局规则"])
        self.assertIn("已有全局规则", strategy.build_active_remember_request("记住").user_prompt)

    def test_remember_honors_model_rejection_without_stage2_or_record(self):
        class Reject:
            def generate_structured(inner, **kwargs):
                self.assertEqual(kwargs["schema_name"], "active_remember")
                self.assertIn(FLASH_STATIC, kwargs["user_prompt"])
                return {"should_retain": False}
        result = run_remember(instruction="记住既有宿主规则", memory_home=self.home, config=self.cfg,
                              stage1_provider_override=Reject(), sync_targets=False)
        self.assertEqual(result["status"], "skipped_not_retained")
        self.assertEqual(self.engine.count_dirty_records(), 0)
        self.assertEqual(self.engine.list_records(), [])

    def test_scan_remember_and_consolidate_inject_host_context(self):
        seen = []
        class Provider:
            def generate_structured(inner, **kwargs):
                seen.append((kwargs["schema_name"], kwargs["user_prompt"]))
                if kwargs["schema_name"] == "memory_consolidation":
                    return {"updated_l0_summary": "## General Tips\n", "updated_l1_handbook": "",
                            "tips_list": [], "preferences_list": [], "changelog": "test"}
                return {"should_retain": True, "category": "note", "scope": "project", "title": "New finding",
                        "slug": "finding", "workspace": "/project", "rollout_summary": "Independent project fact"}
        provider = Provider()
        self.engine.save_rules(tips=["已有 L0 提示"], preferences=[])
        run_remember(instruction="记住项目事实", memory_home=self.home, config=self.cfg,
                     stage1_provider_override=provider, stage2_provider_override=provider, sync_targets=False)
        path = self.root / "session.jsonl"
        path.write_text("sandbox session", encoding="utf-8")
        session = CanonicalSession("agy:sandbox", "agy", "sandbox", "/project", str(path), path.stat().st_mtime,
                                   turns=[CanonicalTurn("remember", "verified")])
        class Adapter:
            def discover_files(inner):
                return [(session.session_key, path, session.source_mtime)]
            def parse_session(inner, source, **kwargs):
                return session
        self.cfg.ingest.enabled_adapters = ["agy"]
        with patch("trimemory.adapters.get_adapter", return_value=Adapter()):
            scan = run_scan(memory_home=self.home, config=self.cfg, provider_override=provider)
        self.assertEqual(scan["failed"], 0)
        run_consolidate(memory_home=self.home, config=self.cfg, provider_override=provider, sync_targets=False)
        self.assertEqual({name for name, _ in seen}, {"active_remember", "stage1_extraction", "memory_consolidation"})
        self.assertTrue(all(FLASH_STATIC in prompt and "已有 L0 提示" in prompt for _, prompt in seen))


class L0PriorityTests(L0Sandbox):
    def test_priority_safety_dates_and_project_paths(self):
        for marker in ("最高优先级", "永久禁止", "红线", "[PIN]", "严禁执行 `git push`", "CRITICAL", "NEVER", "HARD RULE"):
            self.assertEqual(classify_l0_rule_priority(marker + " /Users/demo/workspace/code/project"), 0)
            self.assertEqual(classify_l0_rule_priority(marker + " 截至 2026-11-08"), 2)
        for rule in ("2026-11-08实测记录", "2026-11-08 核查", "2026-11-08核验",
                     "as of 2026-11-08 snapshot", "/Users/demo/workspace/doc/spec",
                     "runbooks/project/SKILL.md", "~/.codex/automations/daily",
                     "/Users/demo/projects/service/config"):
            self.assertEqual(classify_l0_rule_priority(rule), 2)
        self.assertEqual(classify_l0_rule_priority("默认使用简体中文沟通"), 1)

    def test_compaction_keeps_critical_early_rule_and_original_order(self):
        blocks = ["[PIN] safety", "general older", "general newer", "截至 2026-11-08 snapshot"]
        result = _select_tail_blocks(blocks, 54, "omitted {count}")
        self.assertIn("[PIN] safety", result)
        self.assertIn("general newer", result)
        self.assertNotIn("snapshot", result)
        self.assertNotIn("older", result)
        self.assertLess(result.index("[PIN]"), result.index("newer"))
        self.assertTrue(result.startswith("omitted 2\n"))
        self.assertLessEqual(len(result.encode("utf-8")), 54)

    def test_compaction_full_text_empty_blocks_and_tiny_budget(self):
        blocks = ["", "[PIN] 中文红线", "", "普通建议"]
        result = _select_tail_blocks(blocks, 40, "略 {count}")
        self.assertIn("[PIN]", result)
        self.assertLessEqual(len(result.encode("utf-8")), 40)
        self.assertEqual(_select_tail_blocks(["first", "last"], 100, "omit {count}"), "- first\n- last")
        self.assertEqual(_select_tail_blocks([], 20, "omit {count}"), "")
        self.assertLessEqual(len(_select_tail_blocks(["long text"], 3, "omit {count}").encode("utf-8")), 3)


class LLMSemanticHygieneTests(L0Sandbox):
    def setUp(self):
        super().setUp()
        self.general = "[PIN] 永久禁止在生产库运行破坏性清理；网关服务必须原子重启。"
        self.agy_duplicate = "凭证禁止存入钥匙串，个人配置可明文保存。"
        self.codex_duplicate = "终端操作由 AI 自主执行，仅系统密码和提权提示交给用户。"
        self.detail = "截至 2026-11-08 Widget `delta_refresh` 实测记录。"
        self.l1 = ("# Task Group: Widget maintenance\n\nExisting durable narrative.\n\n## 关联 L2 档案\n\n"
                   "# Task Group: Untouched\n\nPreserve this exact narrative.\n\n## 关联 L2 档案\n")
        shared = "## General Tips\n- " + FLASH_RULE + "\n- " + self.detail + "\n- " + self.general + "\n"
        self.engine.apply_consolidation_patch(ConsolidationPatch(updated_l0_summary=shared, updated_l1_handbook=self.l1))
        self.engine.save_rules(tips=[], preferences=[self.agy_duplicate, "保留 AGY 独立边界"], view="agy_only")
        self.engine.save_rules(tips=[self.codex_duplicate, "保留 Codex 独立边界"], preferences=[], view="codex_only")
        self.views = self.engine.read_l0_views()
        self.strategy = ThreeTierStrategy()
        self.strategy.set_l0_views(self.views)
        self.strategy.set_host_static_rules(extract_static_host_rules([str(self.target)]), [FLASH_RULE])
        self.raw = {"updated_l0_summary": self.views["shared"], "updated_l0_agy": self.views["agy"],
                    "updated_l0_codex": self.views["codex"], "updated_l1_handbook": "",
                    "tips_list": [FLASH_RULE], "preferences_list": [], "changelog": "model hygiene"}
        self.seen = []

    def provider(self, raw):
        seen = self.seen
        class Provider:
            def generate_structured(inner, **kwargs):
                seen.append(kwargs)
                return copy.deepcopy(raw)
        return Provider()

    def consolidate(self, raw=None, records=None):
        return self.strategy.run_consolidation(provider=self.provider(self.raw if raw is None else raw),
                dirty_records=records or [], current_l0_summary=self.views["shared"],
                current_l1_handbook=self.engine.read_l1_handbook())

    def test_schema_requires_semantic_decisions_and_prompt_has_chapter_evidence(self):
        fields = CONSOLIDATION_SCHEMA["properties"]
        self.assertIn("host_duplicate_l0_rules", CONSOLIDATION_SCHEMA["required"])
        self.assertEqual(fields["host_duplicate_l0_rules"]["items"], {"type": "string"})
        self.assertEqual(fields["demoted_l0_rules"]["items"]["required"], ["rule", "target_group", "l1_bullet"])
        self.consolidate()
        request = self.seen[0]
        self.assertIn(FLASH_STATIC, request["user_prompt"])
        self.assertIn(self.agy_duplicate, request["user_prompt"])
        self.assertIn(self.codex_duplicate, request["user_prompt"])
        self.assertIn("Existing durable narrative.", request["user_prompt"])
        self.assertIn("host_duplicate_l0_rules", request["system_prompt"])
        self.assertIn("demoted_l0_rules", request["system_prompt"])
        self.assertIn("Never demote core cross-project safety invariants", request["system_prompt"])

    def test_missing_decision_fields_do_not_trigger_heuristic_deletion(self):
        result = self.consolidate()
        self.engine.apply_consolidation_patch(result)
        self.assertIn(FLASH_RULE, self.engine.get_rules()["tips"])
        self.assertIn(self.detail, self.engine.get_rules()["tips"])
        self.assertEqual(self.engine.read_l1_handbook(), self.l1)

    def test_model_authorized_duplicates_remove_shared_and_specific_rules_without_readding(self):
        self.raw["host_duplicate_l0_rules"] = [FLASH_RULE, self.agy_duplicate, self.codex_duplicate, "虚构规则"]
        duplicates = self.raw["host_duplicate_l0_rules"][:3]
        records = []
        for app in ("universal", "agy_only", "codex_only"):
            for category, field in (("tip", "extracted_tips"), ("preference", "extracted_preferences")):
                records.append(MemoryRecord(id=app + category, slug=app + category, source_agent="manual",
                    category=category, title=app, applicability=app,
                    raw_memory=json.dumps({"scope": "global", field: duplicates})))
        result = self.consolidate(records=records)
        self.assertNotIn(bullet_key("虚构规则"), result.rescoping_revoked)
        for rule in duplicates:
            self.assertIn(bullet_key(rule), result.rescoping_revoked)
            for view in (result.updated_l0_summary, result.updated_l0_agy, result.updated_l0_codex):
                self.assertNotIn(rule, view)
            self.assertNotIn(rule, result.tips_list + result.preferences_list)
        self.engine.apply_consolidation_patch(result)
        self.assertIn(self.general, self.engine.get_rules()["tips"])
        self.assertEqual(self.engine.get_rules("agy_only")["preferences"], ["保留 AGY 独立边界"])
        self.assertEqual(self.engine.get_rules("codex_only")["tips"], ["保留 Codex 独立边界"])
        self.assertEqual(self.engine.read_l1_handbook(), self.l1)

    def test_demotion_appends_model_bullet_before_refs_and_syncs_database(self):
        concise = "Widget 的 delta_refresh 已实测通过，需保留原检查点。"
        self.raw["demoted_l0_rules"] = [{"rule": self.detail, "target_group": "  WIDGET maintenance  ", "l1_bullet": concise}]
        result = self.consolidate()
        self.assertNotIn(self.detail, result.updated_l0_summary)
        self.assertIn(bullet_key(self.detail), result.rescoping_revoked)
        self.assertIn("- " + concise, result.updated_l1_handbook)
        self.assertLess(result.updated_l1_handbook.index(concise), result.updated_l1_handbook.index("## 关联 L2 档案"))
        self.assertTrue(result.updated_l1_handbook.endswith(self.l1[self.l1.index("# Task Group: Untouched"):]))
        self.engine.apply_consolidation_patch(result)
        group = next(g for g in self.engine.list_records(category="task_group") if g.title == "Widget maintenance")
        self.assertIn(concise, group.summary)
        self.assertTrue(list((self.home / "index/.backups").glob("memory.*.bak.md")))

    def test_model_reports_already_covered_with_empty_bullet(self):
        self.l1 = self.l1.replace("Existing durable narrative.", "Widget 的 delta_refresh 在 2026-11-08 已实测通过。")
        self.engine.apply_consolidation_patch(ConsolidationPatch(
            updated_l0_summary=self.views["shared"], updated_l1_handbook=self.l1))
        self.raw["demoted_l0_rules"] = [{"rule": self.detail, "target_group": "Widget maintenance", "l1_bullet": ""}]
        result = self.consolidate()
        self.engine.apply_consolidation_patch(result)
        self.assertEqual(self.engine.read_l1_handbook(), self.l1)
        self.assertNotIn(self.detail, self.engine.read_l0_summary())

    def test_unknown_target_and_unknown_rule_do_not_authorize_deletion_or_append(self):
        for rule, target in ((self.detail, "Does not exist"), ("虚构旧规则", "Widget maintenance")):
            with self.subTest(rule=rule, target=target):
                self.raw["updated_l0_summary"] = "## General Tips\n"
                self.raw["demoted_l0_rules"] = [{"rule": rule, "target_group": target, "l1_bullet": "不得插入的内容"}]
                result = self.consolidate()
                self.assertIn(self.detail, result.updated_l0_summary)
                self.assertNotIn(bullet_key(self.detail), result.rescoping_revoked)
                self.assertEqual(result.updated_l1_handbook, self.l1)

    def test_archived_group_does_not_accept_demotion(self):
        group = next(g for g in self.engine.list_records(category="task_group") if g.title == "Widget maintenance")
        self.engine.archive_record(group.id)
        archived = self.engine.read_l1_handbook()
        self.raw["demoted_l0_rules"] = [{"rule": self.detail, "target_group": "Widget maintenance", "l1_bullet": "不得插入"}]
        result = self.consolidate()
        self.assertIn(self.detail, result.updated_l0_summary)
        self.assertEqual(result.updated_l1_handbook, archived)

    def test_invalid_semantic_decision_fields_fail_validation(self):
        invalid = (("host_duplicate_l0_rules", None), ("host_duplicate_l0_rules", [5]),
                   ("demoted_l0_rules", {}), ("demoted_l0_rules", ["bad"]),
                   ("demoted_l0_rules", [{"rule": self.detail, "target_group": "Widget maintenance", "l1_bullet": 3}]),
                   ("demoted_l0_rules", [{"rule": self.detail, "target_group": "Widget maintenance"}]))
        for field, value in invalid:
            with self.subTest(field=field, value=value):
                raw = {**self.raw, field: value}
                with self.assertRaisesRegex(ProviderError, field):
                    self.consolidate(raw)

    def test_audit_no_longer_reports_semantic_candidates(self):
        audit = self.engine.audit_hierarchy()
        self.assertNotIn("l0_static_duplicates", audit)
        self.assertNotIn("l0_demotion_candidates", audit)
        self.assertTrue(audit["healthy"])

    def test_pipeline_commits_model_decisions_with_standard_backup_and_sync(self):
        self.engine.upsert_record(MemoryRecord(id="dirty", source_agent="manual", slug="dirty", category="note",
                                 title="Independent finding", summary="Test evidence"), write_markdown=False)
        self.raw["host_duplicate_l0_rules"] = [FLASH_RULE, self.agy_duplicate]
        self.raw["demoted_l0_rules"] = [{"rule": self.detail, "target_group": "Widget maintenance", "l1_bullet": "Widget 新增项目要点"}]
        result = run_consolidate(memory_home=self.home, config=self.cfg, provider_override=self.provider(self.raw))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.engine.count_dirty_records(), 0)
        self.assertNotIn(FLASH_RULE, self.engine.read_l0_summary())
        self.assertNotIn(self.agy_duplicate, self.engine.get_rules("agy_only")["preferences"])
        self.assertIn("Widget 新增项目要点", self.engine.read_l1_handbook())
        self.assertEqual(len(result["synced_targets"]), 1)
        self.assertIn(FLASH_STATIC, self.target.read_text(encoding="utf-8"))
        self.assertIn("<trimemory ", self.target.read_text(encoding="utf-8"))
        self.assertIn("<l0_memory_summary ", self.target.read_text(encoding="utf-8"))
        self.assertIn("</l0_memory_summary>\n</trimemory>", self.target.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()



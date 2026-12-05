from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from trimemory.config import AppConfig
from trimemory.hierarchy import (
    match_task_group_for_auto_attach,
    match_task_group_for_record,
    merge_l1_sections,
    parse_l1_groups,
)
from trimemory.models import (
    CanonicalSession,
    CanonicalTurn,
    ConsolidationPatch,
    MemoryRecord,
    ProviderError,
)
from trimemory.pipelines.async_pipeline import run_consolidate, run_scan
from trimemory.rules import (
    classify_l0_rule_priority,
    extract_static_host_rules,
    extract_static_host_rules_by_view,
)
from trimemory.storage import StateManager, StorageEngine
from trimemory.strategies import get_strategy
from trimemory.strategies.three_tier import CONSOLIDATION_SCHEMA


class _SandboxMixin:
    def _init_sandbox(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="trimemory-pipe-opt-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "mem_home"
        self.agy_brain = self.root / "agy_brain"
        self.codex_home = self.root / "codex_home"
        self.agy_rules = self.root / ".gemini" / "AGENTS.md"
        self.codex_rules = self.root / ".codex" / "AGENTS.md"
        self.shared_rules = self.root / "shared" / "AGENTS.md"
        for p in (self.agy_rules, self.codex_rules, self.shared_rules):
            p.parent.mkdir(parents=True, exist_ok=True)
        env = patch.dict(
            os.environ,
            {
                "HOME": str(self.root),
                "TRIMEMORY_HOME": str(self.home),
                "TRIMEMORY_AGY_BRAIN_DIR": str(self.agy_brain),
                "TRIMEMORY_CODEX_HOME": str(self.codex_home),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.cfg = AppConfig(
            instruction_targets=[str(self.shared_rules), str(self.agy_rules), str(self.codex_rules)]
        )
        self.cfg.ingest.enabled_adapters = ["agy"]
        self.cfg.ingest.idle_seconds = 0
        self.cfg.ingest.agy_brain_dir = str(self.agy_brain)
        self.cfg.ingest.codex_sessions_dir = str(self.codex_home / "sessions")
        self.engine = StorageEngine(memory_home=self.home)
        self.state = StateManager(memory_home=self.home)


class Stage2HygieneAndHierarchyTests(unittest.TestCase, _SandboxMixin):
    def setUp(self) -> None:
        self._init_sandbox()

    def test_classify_two_args_and_host_rules_prompt_omits_empty_sections(self) -> None:
        self.assertEqual(classify_l0_rule_priority("默认使用简体中文"), 1)
        self.assertEqual(classify_l0_rule_priority("Widget 规则", "截至 2026-11-08 实测记录"), 2)

        strategy = get_strategy("three_tier")
        strategy.set_host_static_rules(["Static only rule"])
        p_stage2 = strategy._host_rules_prompt(include_existing=False)
        self.assertIn("Static only rule", p_stage2)
        self.assertNotIn("现有 L0 规则：", p_stage2)

        strategy.set_host_static_rules([], ["Existing only rule"])
        p_stage1 = strategy._host_rules_prompt(include_existing=True)
        self.assertIn("Existing only rule", p_stage1)
        self.assertNotIn("宿主静态规则：", p_stage1)

    def test_hygiene_context_pruned_capped_and_density_guided(self) -> None:
        l0 = "## General Tips\n- 截至 2026-11-08 `sysmonitor` 菜单栏卡死已加锁修复。\n"
        # Build > 4000 chars total active L1 body with 1 matching group, 2 unrelated groups, and 1 oversized matching group.
        unrelated_body = "完全无关的章节详情 " + ("X" * 2200)
        matching_body = "SysMonitor 原先的稳定结论。\n\n## 关联 L2 档案\n"
        big_matching_body = "SysMonitor 大型归档章节 " + ("Y" * 19500)
        l1 = (
            f"# Task Group: SysMonitor 菜单栏监控\n[workspace: /demo/code/sysmonitor]\n\n{matching_body}\n"
            f"# Task Group: CapturePad 录屏工具\n[workspace: /demo/code/capturepad]\n\n{unrelated_body}\n\n## 关联 L2 档案\n\n"
            f"# Task Group: RemoteBridge 遥控器\n[workspace: /demo/code/remotebridge]\n\n{unrelated_body}\n\n## 关联 L2 档案\n\n"
            f"# Task Group: SysMonitor 历史重放\n[workspace: /demo/code/sysmonitor-old]\n\n{big_matching_body}\n\n## 关联 L2 档案\n"
        )
        seen = []

        class InspectProvider:
            def generate_structured(self, **kwargs):
                seen.append(kwargs)
                return {
                    "updated_l0_summary": l0,
                    "updated_l0_agy": l0,
                    "updated_l0_codex": l0,
                    "updated_l1_handbook": "",
                    "tips_list": [],
                    "preferences_list": [],
                    "host_duplicate_l0_rules": [],
                    "demoted_l0_rules": [],
                    "changelog": "no-op",
                }

        strategy = get_strategy("three_tier")
        strategy.run_consolidation(
            provider=InspectProvider(),
            dirty_records=[],
            current_l0_summary=l0,
            current_l1_handbook=l1,
        )
        req = seen[0]
        self.assertIn("<= 3000", req["system_prompt"])
        self.assertNotIn("should_retain", req["system_prompt"])
        self.assertNotIn("rollout_summary", req["system_prompt"])
        self.assertEqual(req["system_prompt"].count("Gate 4"), 1)
        self.assertEqual(
            set(CONSOLIDATION_SCHEMA["properties"]),
            {
                "updated_l0_summary",
                "updated_l0_agy",
                "updated_l0_codex",
                "updated_l1_handbook",
                "tips_list",
                "preferences_list",
                "host_duplicate_l0_rules",
                "demoted_l0_rules",
                "changelog",
            },
        )
        marker = "L0 下沉参照：活跃 L1 正文（只读参照，无需复述未变章节）：\n"
        self.assertIn(marker, req["user_prompt"])
        after = req["user_prompt"].split(marker, 1)[1].split("\n\n待合并记录：", 1)[0]
        self.assertLessEqual(len(after), 20000)
        parsed = json.loads(after)
        titles = [item["title"] for item in parsed]
        self.assertIn("SysMonitor 菜单栏监控", titles)
        self.assertNotIn("CapturePad 录屏工具", titles)
        self.assertNotIn("RemoteBridge 遥控器", titles)

    def test_merge_l1_sections_preserves_uneditable_prose_and_rescues_file_links(self) -> None:
        old = (
            "# Task Group: Editable\n[workspace: /demo/a]\n\nOld editable prose.\n\n## 关联 L2 档案\n- 笔记与磁盘复盘：`notes/a.md`\n\n"
            "# Task Group: Frozen\n[workspace: /demo/b]\n\nExact frozen prose line.\n\n## 关联 L2 档案\n- 磁盘复盘：`rollouts/existing.md`\n"
        )
        proposed = (
            "# Task Group: Editable\n[workspace: /demo/a]\n\nUpdated editable prose.\n\n## 关联 L2 档案\n- 笔记与磁盘复盘：`notes/a.md`\n\n"
            "# Task Group: Frozen\n[workspace: /demo/b]\n\nAccidental hallucinated prose rewrite citing [server.py](file:///repo/src/server.py#L10)!\n\n"
            "## 关联 L2 档案\n"
            "- 磁盘复盘：[existing](file:///tmp/mem/rollouts/existing.md)、"
            "[new-note](file:///tmp/mem/notes/new-note.md)、"
            "[new-rb](file:///tmp/mem/runbooks/deploy/SKILL.md)\n"
        )
        merged = merge_l1_sections(old, proposed, {"editable"}, editable_titles={"editable"})
        self.assertIn("Updated editable prose.", merged)
        self.assertIn("Exact frozen prose line.", merged)
        self.assertNotIn("Accidental hallucinated prose rewrite", merged)
        self.assertNotIn("server.py", merged)
        self.assertIn("`notes/new-note.md`", merged)
        self.assertIn("`runbooks/deploy/SKILL.md`", merged)
        self.assertEqual(merged.count("rollouts/existing.md"), 1)

        # Normal code links like [server.py](file:///repo/src/server.py#L10) in prose
        # or sections must NOT be rescued into ## 关联 L2 档案 as bogus slug refs.
        proposed_no_new = (
            "# Task Group: Frozen\n[workspace: /demo/b]\n\n"
            "Ignored prose change citing [server.py](file:///repo/src/server.py#L10) and "
            "[config.json](file:///repo/config.json#L1-L20).\n\n"
            "## 关联 L2 档案\n- 磁盘复盘：[existing](file:///tmp/mem/rollouts/existing.md)\n"
        )
        unchanged = merge_l1_sections(old, proposed_no_new, set(), editable_titles=set())
        self.assertNotIn("server.py", unchanged)
        self.assertNotIn("config.json", unchanged)
        self.assertEqual(unchanged, old)

    def test_topic_corroborated_routing_for_contaminated_workspaces(self) -> None:
        handbook = (
            "# Task Group: EdgeRelay 自管服务与配额\n"
            "[workspace: /demo/workspace/code/自动化任务]\n"
            "## 关联 L2 档案\n- 磁盘复盘：`rollouts/edgerelay-quota.md`\n\n"
            "# Task Group: SysMonitor 菜单栏系统监控\n"
            "[workspace: /demo/workspace/code/SysMonitor]\n"
            "## 关联 L2 档案\n- 磁盘复盘：`rollouts/sysmon-helper.md`\n"
        )
        groups = parse_l1_groups(handbook)

        # Contaminated cwd not sharing directory prefix, strong >= 2 topic match.
        rec_cpa = MemoryRecord(
            id="relay-1",
            slug="edgerelay-quota-fix",
            source_agent="codex",
            category="rollout",
            title="EdgeRelay 配额修复",
            workspace="/tmp/random-worktree/scratch",
        )
        self.assertEqual(match_task_group_for_record(rec_cpa, groups), "EdgeRelay 自管服务与配额")
        self.assertEqual(match_task_group_for_auto_attach(rec_cpa, groups), "EdgeRelay 自管服务与配额")

        # Unique basename + topic corroboration across relocated checkout.
        rec_status = MemoryRecord(
            id="st-1",
            slug="sysmonitor-menubar-crash",
            source_agent="agy",
            category="rollout",
            title="菜单栏刷新问题",
            workspace="/tmp/worktrees/SysMonitor",
        )
        self.assertEqual(match_task_group_for_record(rec_status, groups), "SysMonitor 菜单栏系统监控")
        self.assertEqual(match_task_group_for_auto_attach(rec_status, groups), "SysMonitor 菜单栏系统监控")

        # Weak 1-token overlap without basename corroboration does not auto-route.
        rec_weak = MemoryRecord(
            id="wk-1",
            slug="status-unrelated",
            source_agent="agy",
            category="rollout",
            title="其他话题",
            workspace="/tmp/unrelated/xyz",
        )
        self.assertIsNone(match_task_group_for_record(rec_weak, groups))
        self.assertIsNone(match_task_group_for_auto_attach(rec_weak, groups))


class PerClientStaticRuleGuardTests(unittest.TestCase, _SandboxMixin):
    def setUp(self) -> None:
        self._init_sandbox()

    def test_extract_static_host_rules_by_view_and_single_client_shared_guard(self) -> None:
        self.shared_rules.write_text("- Shared baseline rule.\n", encoding="utf-8")
        self.agy_rules.write_text("- Never use bun --test-worker processes.\n", encoding="utf-8")
        self.codex_rules.write_text("- Only codex static rule.\n", encoding="utf-8")

        grouped = extract_static_host_rules_by_view(self.cfg.instruction_targets, self.cfg.target_views)
        self.assertEqual(grouped["shared"], ["Shared baseline rule."])
        self.assertEqual(grouped["agy"], ["Never use bun --test-worker processes."])
        self.assertEqual(grouped["codex"], ["Only codex static rule."])
        self.assertEqual(
            extract_static_host_rules(self.cfg.instruction_targets),
            ["Shared baseline rule.", "Never use bun --test-worker processes.", "Only codex static rule."],
        )

        # Common bullets present in both AGY and Codex targets must hoist into shared without duplication.
        self.agy_rules.write_text("- Common cross-client rule.\n- Never use bun --test-worker processes.\n", encoding="utf-8")
        self.codex_rules.write_text("- Common cross-client rule.\n- Only codex static rule.\n", encoding="utf-8")
        hoisted = extract_static_host_rules_by_view([str(self.agy_rules), str(self.codex_rules)], self.cfg.target_views)
        self.assertEqual(hoisted["shared"], ["Common cross-client rule."])
        self.assertEqual(hoisted["agy"], ["Never use bun --test-worker processes."])
        self.assertEqual(hoisted["codex"], ["Only codex static rule."])

        # Restore original fixtures for the remainder of the test
        self.agy_rules.write_text("- Never use bun --test-worker processes.\n", encoding="utf-8")
        self.codex_rules.write_text("- Only codex static rule.\n", encoding="utf-8")

        # Shared rule "禁止 bun --test-worker" is covered ONLY by AGY's static AGENTS.md.
        agy_only_covered_shared = "禁止使用 bun --test-worker 进程。"
        truly_shared = "Shared baseline rule."
        keep_shared = "始终保持可点击文件链接。"
        initial_shared = (
            "## User preferences\n"
            f"- {keep_shared}\n\n"
            "## General Tips\n"
            f"- {agy_only_covered_shared}\n"
            f"- {truly_shared}\n"
        )
        self.engine.apply_consolidation_patch(
            ConsolidationPatch(
                updated_l0_summary=initial_shared,
                updated_l0_agy=initial_shared,
                updated_l0_codex=initial_shared,
                updated_l1_handbook="# Memory\n",
            )
        )
        self.engine.upsert_record(
            MemoryRecord(
                id="trigger-note",
                slug="trigger-note",
                source_agent="manual",
                category="note",
                title="Trigger",
                workspace="",
                summary="Keep consolidating",
            )
        )

        class DupProvider:
            def generate_structured(self, **_kwargs):
                clean = f"## User preferences\n- {keep_shared}\n\n## General Tips\n"
                return {
                    "updated_l0_summary": clean,
                    "updated_l0_agy": clean,
                    "updated_l0_codex": clean,
                    "updated_l1_handbook": "",
                    "tips_list": [],
                    "preferences_list": [keep_shared],
                    "host_duplicate_l0_rules": [agy_only_covered_shared, truly_shared],
                    "demoted_l0_rules": [],
                    "changelog": "dedup check",
                }

        res = run_consolidate(
            memory_home=self.home,
            config=self.cfg,
            provider_override=DupProvider(),
            sync_targets=False,
        )
        self.assertEqual(res["status"], "ok")
        views = self.engine.read_l0_views()
        # Removed globally for truly_shared; removed from shared and agy for agy_only_covered_shared,
        # while PRESERVED in codex overlay so Codex does not lose the rule!
        self.assertNotIn(truly_shared, views["shared"])
        self.assertNotIn(truly_shared, views["agy"])
        self.assertNotIn(truly_shared, views["codex"])

        self.assertNotIn(agy_only_covered_shared, views["shared"])
        self.assertNotIn(agy_only_covered_shared, views["agy"])
        self.assertIn(agy_only_covered_shared, views["codex"])
        self.assertIn(agy_only_covered_shared, self.engine.get_rules("codex_only")["tips"])
        self.assertEqual(self.engine.get_rules("agy_only")["tips"], [])


class PipelineLockRelocationWindowRetryTests(unittest.TestCase, _SandboxMixin):
    def setUp(self) -> None:
        self._init_sandbox()

    def test_consolidate_releases_lock_during_llm_and_aborts_on_concurrent_mutation(self) -> None:
        self.engine.save_rules(tips=["Initial tip"], preferences=[])
        self.engine.upsert_record(
            MemoryRecord(
                id="dirty-1",
                slug="dirty-1",
                source_agent="manual",
                category="note",
                title="Dirty",
                summary="Finding",
            )
        )
        lock_acquired_during_llm = []

        class ConcurrentMutateProvider:
            def generate_structured(self, **_kwargs):
                # Lock must NOT be held during slow LLM call!
                with StateManager(self._home).lock("consolidate", timeout=0.5):
                    lock_acquired_during_llm.append(True)
                    StorageEngine(self._home).save_rules(tips=["Initial tip", "Concurrent edit"], preferences=[])
                return {
                    "updated_l0_summary": "## General Tips\n- Initial tip\n",
                    "updated_l0_agy": "## General Tips\n- Initial tip\n",
                    "updated_l0_codex": "## General Tips\n- Initial tip\n",
                    "updated_l1_handbook": "",
                    "tips_list": ["Initial tip"],
                    "preferences_list": [],
                    "host_duplicate_l0_rules": [],
                    "demoted_l0_rules": [],
                    "changelog": "stale patch",
                }

            def __init__(self, home: Path):
                self._home = home

        res = run_consolidate(
            memory_home=self.home,
            config=self.cfg,
            provider_override=ConcurrentMutateProvider(self.home),
            sync_targets=False,
        )
        self.assertEqual(lock_acquired_during_llm, [True])
        self.assertEqual(res["status"], "aborted_concurrent_modification")
        self.assertIn("Concurrent edit", self.engine.get_rules()["tips"])
        self.assertIsNone(self.engine.get_record("dirty-1").consolidated_at)

    def test_check_dirty_privacy_relocates_missing_transcript_and_blocks_missing(self) -> None:
        moved = self.agy_brain / "relocated-sess" / ".system_generated" / "logs" / "transcript_full.jsonl"
        moved.parent.mkdir(parents=True, exist_ok=True)
        moved.write_text(
            json.dumps({"type": "USER_INPUT", "content": "verified clean", "created_at": 100}) + "\n",
            encoding="utf-8",
        )
        stale_path = str(self.root / "old-missing-location" / "transcript.jsonl")
        rec_ok = self.engine.upsert_record(
            MemoryRecord(
                id="agy:relocated-sess",
                slug="reloc",
                source_agent="agy",
                category="note",
                title="Relocated",
                summary="Clean relocated finding",
                transcript_path=stale_path,
            )
        )
        rec_missing = self.engine.upsert_record(
            MemoryRecord(
                id="agy:truly-missing",
                slug="missing",
                source_agent="agy",
                category="note",
                title="Missing",
                summary="Cannot verify privacy",
                transcript_path=str(self.root / "gone" / "missing.jsonl"),
            )
        )

        # Adapter stub implementing find_session_file on agy adapter.
        class StubAdapter:
            def find_session_file(self, session_key: str):
                if session_key == "agy:relocated-sess":
                    return moved
                return None

            def parse_session(self, path: Path, *, unignored_at: float = 0):
                text = path.read_text(encoding="utf-8")
                return CanonicalSession(
                    session_key="agy:relocated-sess",
                    source_agent="agy",
                    raw_session_id="relocated-sess",
                    workspace="",
                    source_path=str(path),
                    source_mtime=path.stat().st_mtime,
                    turns=[CanonicalTurn("user", "assistant", 100.0)],
                    has_nomem="#nomem" in text,
                )

        class ConsolidateOkProvider:
            def generate_structured(self, **_kwargs):
                return {
                    "updated_l0_summary": "## User preferences\n\n## General Tips\n",
                    "updated_l1_handbook": "# Task Group: Reloc\n\nClean relocated finding.\n\n## 关联 L2 档案\n- SQLite 复盘：`reloc` (`agy:relocated-sess`)\n",
                    "tips_list": [],
                    "preferences_list": [],
                    "changelog": "relocated only",
                }

        with patch("trimemory.adapters.get_adapter", return_value=StubAdapter()):
            res = run_consolidate(
                memory_home=self.home,
                config=self.cfg,
                provider_override=ConsolidateOkProvider(),
                sync_targets=False,
            )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["processed_count"], 1)
        self.assertEqual(self.engine.get_record(rec_ok.id).transcript_path, str(moved))
        self.assertIsNotNone(self.engine.get_record(rec_ok.id).consolidated_at)
        # Missing unlocatable record was blocked and NOT consolidated!
        self.assertIsNone(self.engine.get_record(rec_missing.id).consolidated_at)

        # When ONLY a missing-transcript record exists, run_consolidate returns skipped_unverified without calling LLM.
        with patch("trimemory.adapters.get_adapter", return_value=StubAdapter()):
            res2 = run_consolidate(
                memory_home=self.home,
                config=self.cfg,
                provider_override=ConsolidateOkProvider(),
                sync_targets=False,
            )
        self.assertEqual(res2["status"], "skipped_unverified")

    def test_windowed_scan_tracks_done_windows_distinct_ids_backoff_and_brain_cleanup(self) -> None:
        sess_path = self.agy_brain / "long-conv" / ".system_generated" / "logs" / "transcript_full.jsonl"
        sess_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps({"type": "USER_INPUT", "content": f"question {i}", "created_at": 1000 + i}) + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "content": f"answer {i}", "created_at": 1000 + i}) + "\n"
            for i in range(4)
        ]
        sess_path.write_text("".join(lines), encoding="utf-8")
        mtime = sess_path.stat().st_mtime

        calls = []

        class FailSecondWindowProvider:
            def generate_structured(self, **kwargs):
                calls.append(kwargs["user_prompt"])
                if len(calls) == 2:
                    err = ProviderError("rate limited")
                    err.retryable = True
                    err.retry_after_sec = 120.0
                    raise err
                return {
                    "should_retain": True,
                    "category": "note",
                    "scope": "project",
                    "applicability": "universal",
                    "title": f"Window {len(calls)}",
                    "slug": "same-recurring-slug",
                    "workspace": "/demo/repo",
                    "tags": [],
                    "rollout_summary": f"Summary {len(calls)}",
                    "extracted_tips": [],
                    "extracted_preferences": [],
                    "superseded_slugs": [],
                }

        def fake_windows(turns):
            return [turns[:2], turns[2:]]

        cleaned_calls = []

        def fake_cleanup():
            cleaned_calls.append(True)
            return 2

        import trimemory.adapters.base as adapters_base
        import trimemory.providers.agy_cli as agy_cli_mod

        with patch.object(adapters_base, "iter_turn_windows", fake_windows, create=True), \
             patch.object(agy_cli_mod, "cleanup_stale_agy_cli_brains", fake_cleanup, create=True):
            res1 = run_scan(memory_home=self.home, config=self.cfg, provider_override=FailSecondWindowProvider())

        self.assertEqual(cleaned_calls, [True])
        self.assertEqual(res1["status"], "partial_failure")
        self.assertEqual(res1["written"], 1)
        self.assertEqual(res1["failed"], 1)
        self.assertEqual(self.state.done_windows("agy:long-conv", mtime), {"w0"})
        entry1 = self.state.get_session_state("agy:long-conv")
        self.assertEqual(float(entry1.get("last_extracted_mtime") or 0), 0.0)
        self.assertTrue(entry1.get("last_error_retryable"))
        self.assertFalse(self.state.scan_retry_due("agy:long-conv", mtime, now=time_minus(entry1["scan_retry_after"], 1)))
        self.assertTrue(self.state.scan_retry_due("agy:long-conv", mtime, now=entry1["scan_retry_after"]))

        # Reset retry timer so window 1 can retry; window 0 MUST be skipped and window 1 succeeds with distinct ID!
        data = self.state.load()
        data["conversations"]["agy:long-conv"]["scan_retry_after"] = 0
        self.state.save(data)

        retry_calls = []

        class SucceedWindowTwoProvider:
            def generate_structured(self, **kwargs):
                retry_calls.append(kwargs["user_prompt"])
                return {
                    "should_retain": True,
                    "category": "note",
                    "scope": "project",
                    "applicability": "universal",
                    "title": "Window 2",
                    "slug": "same-recurring-slug",
                    "workspace": "/demo/repo",
                    "tags": [],
                    "rollout_summary": "Summary 2",
                    "extracted_tips": [],
                    "extracted_preferences": [],
                    "superseded_slugs": [],
                }

        with patch.object(adapters_base, "iter_turn_windows", fake_windows, create=True):
            res2 = run_scan(memory_home=self.home, config=self.cfg, provider_override=SucceedWindowTwoProvider())

        self.assertEqual(res2["status"], "ok")
        self.assertEqual(len(retry_calls), 1)
        self.assertIn("question 2", retry_calls[0])
        self.assertEqual(self.state.done_windows("agy:long-conv", mtime), set())
        entry2 = self.state.get_session_state("agy:long-conv")
        self.assertEqual(float(entry2["last_extracted_mtime"]), mtime)
        records = [r for r in self.engine.list_records(status="active") if r.slug == "same-recurring-slug"]
        self.assertEqual(len(records), 2)
        self.assertNotEqual(records[0].id, records[1].id)

    def test_state_set_ignored_persist_flag_and_retry_backoff_clamping(self) -> None:
        preview = self.state.set_ignored("agy:s1", ignored=True, reason="preview", persist=False)
        self.assertTrue(preview["ignored"])
        self.assertIsNone(self.state.get_session_state("agy:s1"))

        persisted = self.state.set_ignored("agy:s1", ignored=True, reason="cli", persist=True)
        self.assertTrue(persisted["ignored"])
        self.assertTrue(self.state.get_session_state("agy:s1")["ignored"])

        with patch("trimemory.storage.state.time.time", return_value=5_000):
            self.state.mark_scan_failed(
                "agy:clamped-low", mtime=1, source_agent="agy", source_path="x",
                retryable=True, retry_after_sec=5.0,
            )
            self.state.mark_scan_failed(
                "agy:clamped-high", mtime=1, source_agent="agy", source_path="x",
                retryable=True, retry_after_sec=99_999.0,
            )
        self.assertFalse(self.state.scan_retry_due("agy:clamped-low", 1, now=5_059))
        self.assertTrue(self.state.scan_retry_due("agy:clamped-low", 1, now=5_060))
        self.assertFalse(self.state.scan_retry_due("agy:clamped-high", 1, now=8_599))
        self.assertTrue(self.state.scan_retry_due("agy:clamped-high", 1, now=8_600))


def time_minus(ts: float, delta: float) -> float:
    return float(ts) - delta


if __name__ == "__main__":
    unittest.main()

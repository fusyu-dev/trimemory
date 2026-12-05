from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from trimemory.config import AppConfig, save_config
from trimemory.eval_harness import run_offline_eval
from trimemory.hierarchy import (
    TaskGroupSection,
    _group_topic_scores,
    match_task_group_for_record,
    match_unscoped_task_group,
    parse_l0_workspace_group_hints,
    parse_l1_groups,
)
from trimemory.models import (
    CanonicalSession,
    CanonicalTurn,
    ConsolidationPatch,
    MemoryRecord,
    ProviderError,
    SafetyGateError,
)
from trimemory.pipelines import run_consolidate, run_remember, run_scan
from trimemory.rules import dedupe_l0_escaped_variants, loose_bullet_key
from trimemory.storage import StateManager, StorageEngine
from trimemory.sync_targets import sync_instruction_targets


class _IsolatedPipelineSandbox(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="trimemory-swarm-pipe-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "mem_home"
        self.agy_brain = self.root / "agy_brain"
        self.codex_home = self.root / "codex_home"
        self.agy_target = self.root / ".gemini" / "config" / "AGENTS.md"
        self.codex_target = self.root / ".codex" / "AGENTS.md"
        for p in (self.agy_brain, self.codex_home, self.agy_target.parent, self.codex_target.parent):
            p.mkdir(parents=True, exist_ok=True)
        self.agy_target.write_text("# AGY Host\n- Static host baseline rule for verification.\n", encoding="utf-8")
        self.codex_target.write_text("# Codex Host\n- Static host baseline rule for verification.\n", encoding="utf-8")

        env = patch.dict(
            os.environ,
            {
                "HOME": str(self.root),
                "TRIMEMORY_HOME": str(self.home),
                "TRIMEMORY_AGY_BRAIN_DIR": str(self.agy_brain),
                "TRIMEMORY_CODEX_HOME": str(self.codex_home),
                "TRIMEMORY_INTERNAL": "0",
                "AGY_MEMORY_INTERNAL": "0",
            },
        )
        env.start()
        self.addCleanup(env.stop)

        self.cfg = AppConfig(instruction_targets=[str(self.agy_target), str(self.codex_target)])
        self.cfg.ingest.enabled_adapters = ["agy"]
        self.cfg.ingest.idle_seconds = 0
        self.cfg.ingest.agy_brain_dir = str(self.agy_brain)
        self.cfg.ingest.codex_home_dir = str(self.codex_home)
        save_config(self.cfg, self.home)
        self.engine = StorageEngine(memory_home=self.home)
        self.state = StateManager(memory_home=self.home)


class ScanHotpathRecallAndTelemetryTests(_IsolatedPipelineSandbox):
    def test_scan_reuses_in_memory_sessions_snapshot_without_repeated_state_loads(self) -> None:
        convs = {}
        discovered = []
        for idx in range(200):
            key = f"agy:done-{idx}"
            p = self.root / f"done-{idx}.jsonl"
            convs[key] = {"last_extracted_mtime": 1000.0, "last_result": "written"}
            discovered.append((key, p, 1000.0))

        fresh_path = self.root / "fresh.jsonl"
        fresh_path.write_text("fresh", encoding="utf-8")
        os.utime(fresh_path, (2000.0, 2000.0))
        discovered.append(("agy:fresh", fresh_path, 2000.0))
        self.state.save({"conversations": convs})

        class BulkAdapter:
            def discover_files(self):
                return discovered

            def parse_session(self, path: Path, **_kwargs):
                return CanonicalSession(
                    session_key="agy:fresh",
                    source_agent="agy",
                    raw_session_id="fresh",
                    workspace="/repo/demo",
                    source_path=str(path),
                    source_mtime=2000.0,
                    turns=[CanonicalTurn("user q", "verified a", 2000.0)],
                )

        class Stage1Ok:
            def generate_structured(self, **_kwargs):
                return {
                    "should_retain": True,
                    "category": "note",
                    "scope": "project",
                    "applicability": "universal",
                    "title": "Fresh Note",
                    "slug": "fresh-note",
                    "workspace": "/repo/demo",
                    "tags": [],
                    "rollout_summary": "Verified fresh conclusion.",
                    "extracted_tips": [],
                    "extracted_preferences": [],
                    "superseded_slugs": [],
                }

        orig_load = StateManager.load
        load_calls = []

        def counting_load(mgr):
            load_calls.append(1)
            return orig_load(mgr)

        with patch("trimemory.adapters.get_adapter", return_value=BulkAdapter()), patch.object(
            StateManager, "load", autospec=True, side_effect=counting_load
        ):
            res = run_scan(memory_home=self.home, config=self.cfg, provider_override=Stage1Ok())

        self.assertEqual(res["written"], 1)
        self.assertIn("duration_ms", res)
        self.assertIn("timestamp", res)
        # 200 unchanged sessions must NOT trigger 200 disk reloads (only initial + 1 processed session writes).
        self.assertLessEqual(len(load_calls), 8)
        last_runs = json.loads((self.home / "sync" / "last_runs.json").read_text(encoding="utf-8"))
        self.assertEqual(last_runs["scan"][-1]["written"], 1)

    def test_structural_skip_records_non_privacy_recalls_and_rotates_scan_log(self) -> None:
        note_rec = self.engine.upsert_record(
            MemoryRecord(
                id="note-1",
                slug="target-note",
                source_agent="manual",
                category="note",
                title="Target Note",
                workspace="/repo/demo",
                summary="Useful reference",
            ),
            write_markdown=True,
            mark_consolidated=True,
        )
        rel_note_path = str(note_rec.source_file)

        p_sub = self.root / "sub.jsonl"
        p_nomem = self.root / "nomem_sub.jsonl"
        p_headless = self.root / "headless.jsonl"
        p_fail = self.root / "fail.jsonl"
        for p in (p_sub, p_nomem, p_headless, p_fail):
            p.write_text("x", encoding="utf-8")

        class MixedSkipAdapter:
            def discover_files(self):
                return [
                    ("agy:sub-ok", p_sub, 3001.0),
                    ("agy:sub-nomem", p_nomem, 3002.0),
                    ("agy:headless", p_headless, 3003.0),
                    ("agy:broken", p_fail, 3004.0),
                ]

            def parse_session(self, path: Path, **_kwargs):
                if path == p_sub:
                    return CanonicalSession(
                        session_key="agy:sub-ok",
                        source_agent="agy",
                        raw_session_id="sub-ok",
                        workspace="/repo/demo",
                        source_path=str(path),
                        source_mtime=3001.0,
                        skip_reason="agy_subagent",
                        recalled_files=[rel_note_path],
                    )
                if path == p_nomem:
                    return CanonicalSession(
                        session_key="agy:sub-nomem",
                        source_agent="agy",
                        raw_session_id="sub-nomem",
                        workspace="/repo/demo",
                        source_path=str(path),
                        source_mtime=3002.0,
                        skip_reason="agy_subagent",
                        has_nomem=True,
                        recalled_files=[rel_note_path],
                    )
                if path == p_headless:
                    return CanonicalSession(
                        session_key="agy:headless",
                        source_agent="agy",
                        raw_session_id="headless",
                        workspace="/repo/demo",
                        source_path=str(path),
                        source_mtime=3003.0,
                        skip_reason="agy_headless_exec",
                        recalled_files=[rel_note_path],
                    )
                raise ValueError("corrupted jsonl line: " + ("E" * 400))

        # Seed oversized scan.log (> 1 MiB) to verify copy-truncate rotation before logging failure.
        scan_log = self.home / "sync" / "logs" / "scan.log"
        scan_log.parent.mkdir(parents=True, exist_ok=True)
        scan_log.write_bytes(b"X" * (1_048_576 + 512))

        with patch("trimemory.adapters.get_adapter", return_value=MixedSkipAdapter()):
            res = run_scan(memory_home=self.home, config=self.cfg, max_items=10)

        self.assertEqual(res["skipped"], 3)
        self.assertEqual(res["failed"], 1)
        # Only `agy:sub-ok` (non-privacy structural skip) increments recall_count (exactly 1, not 3).
        updated_note = self.engine.get_record("note-1")
        self.assertEqual(updated_note.recall_count, 1)

        # Verify scan.log rotation and truncated last_error persistence.
        rotated = self.home / "sync" / "logs" / "scan.log.1"
        self.assertTrue(rotated.is_file())
        self.assertGreater(rotated.stat().st_size, 1_048_576)
        self.assertLess(scan_log.stat().st_size, 2048)
        broken_state = self.state.get_session_state("agy:broken")
        self.assertEqual(broken_state["last_result"], "failed")
        self.assertIn("corrupted jsonl line", broken_state["last_error"])
        self.assertLessEqual(len(broken_state["last_error"]), 300)


class L0EscapeDedupAndSyncBudgetTests(_IsolatedPipelineSandbox):
    def test_loose_bullet_key_and_deterministic_escaped_variant_dedupe(self) -> None:
        clean_rule = (
            "本机进程禁令（最高优先级）：全机永久禁止直接或间接运行隔离测试 worker"
            "（`runner test --worker`、`--isolate` 及默认拉起 worker 的 `runner run test` / `runner run test:changed` / `runner scripts/test.ts`）。"
        )
        escaped_rule = (
            "本机进程禁令（最高优先级）：全机永久禁止直接或间接运行隔离测试 worker"
            r"（`runner test --worker`、`--isolate` 及默认拉起 worker 的 `runner run test` / \`runner run test:changed\` / \`runner scripts/test.ts\`）。"
        )
        self.assertEqual(loose_bullet_key(clean_rule), loose_bullet_key(escaped_rule))
        self.assertNotEqual(loose_bullet_key(r"正则规则：匹配 \d+ 数字"), loose_bullet_key("正则规则：匹配 d+ 数字"))

        # Even if the escaped variant appeared first, dedupe upgrades in-place to the cleaner variant!
        raw_l0 = (
            "## User preferences\n- 默认使用简体中文。\n\n"
            f"## General Tips\n- {escaped_rule}\n- 保留中间规则。\n- {clean_rule}\n\n"
            "## What's in Memory\n### Demo (`/repo/demo`)\n"
        )
        cleaned, removed = dedupe_l0_escaped_variants(raw_l0)
        self.assertEqual(removed, 1)
        self.assertIn(clean_rule, cleaned)
        self.assertNotIn(r"\`runner run test:changed\`", cleaned)
        self.assertIn("## What's in Memory", cleaned)

    def test_consolidation_collapses_escaped_duplicates_and_validates_merged_l0_duplicates(self) -> None:
        clean_rule = "永久禁止运行 `runner run test:changed` 隔离 worker。"
        escaped_rule = r"永久禁止运行 \`runner run test:changed\` 隔离 worker。"
        near_old = "代理网关 NovaProxy 重启必须使用单条 nvx restart 原子命令，禁止拆分为 stop 与 start。"
        near_kept = "代理网关 NovaProxy 重启一律使用单条 `nvx restart` 原子命令，严禁拆分为 `stop` 与 `start`。"
        unrelated_protected = "跨端配置相互独立，切勿混用私有目录。"

        initial_l0 = (
            "## User preferences\n\n"
            "## General Tips\n"
            f"- {escaped_rule}\n"
            f"- {clean_rule}\n"
            f"- {near_old}\n"
            f"- {near_kept}\n"
            f"- {unrelated_protected}\n"
        )
        self.engine.apply_consolidation_patch(
            ConsolidationPatch(updated_l0_summary=initial_l0, updated_l1_handbook="# Task Group: Demo\n\nBody.\n\n## 关联 L2 档案\n")
        )
        self.engine.upsert_record(
            MemoryRecord(id="n1", slug="n1", source_agent="manual", category="note", title="N1", summary="Trigger")
        )

        seen_schemas = []

        class DedupProvider:
            def generate_structured(self, **kwargs):
                seen_schemas.append(kwargs["json_schema"])
                proposed_l0 = f"## User preferences\n\n## General Tips\n- {clean_rule}\n- {near_kept}\n"
                return {
                    "updated_l0_summary": proposed_l0,
                    "updated_l0_agy": proposed_l0,
                    "updated_l0_codex": proposed_l0,
                    "updated_l1_handbook": "",
                    "tips_list": [clean_rule, near_kept],
                    "preferences_list": [],
                    "host_duplicate_l0_rules": [],
                    "demoted_l0_rules": [],
                    "merged_l0_duplicates": [
                        {"removed_rule": near_old, "kept_rule": near_kept},
                        # Low-overlap bogus merge attempt MUST be rejected and keep `unrelated_protected`!
                        {"removed_rule": unrelated_protected, "kept_rule": near_kept},
                    ],
                    "changelog": "collapse escaped & near-dup",
                }

        res = run_consolidate(
            self.cfg,
            memory_home=self.home,
            provider_override=DedupProvider(),
            sync_targets=True,
        )
        self.assertEqual(res["status"], "ok")
        self.assertIn("merged_l0_duplicates", seen_schemas[0]["properties"])
        final_tips = self.engine.get_rules("shared")["tips"]
        self.assertIn(clean_rule, final_tips)
        self.assertNotIn(escaped_rule, final_tips)
        self.assertIn(near_kept, final_tips)
        self.assertNotIn(near_old, final_tips)
        self.assertIn(unrelated_protected, final_tips)

        # Verify sync_targets exposes max_bytes and usage_ratio.
        synced = res["synced_targets"]
        self.assertEqual(len(synced), 2)
        for item in synced:
            self.assertEqual(item["max_bytes"], 23000)
            self.assertEqual(item["usage_ratio"], round(item["expanded_bytes"] / 23000, 4))


class ActiveRememberPipelineTests(_IsolatedPipelineSandbox):
    def test_remember_fast_path_with_workspace_candidate_capping_and_manual_overlay_revocation(self) -> None:
        self.engine.save_rules(tips=["Keep shared tip"], preferences=[])
        self.engine.save_rules(tips=["AGY 专属旧规则待废除"], preferences=[], view="agy_only")
        for idx in range(35):
            self.engine.upsert_record(
                MemoryRecord(
                    id=f"cand-{idx}",
                    slug=f"topic-{idx}",
                    source_agent="manual",
                    category="note",
                    title=f"Candidate {idx}",
                    workspace="/repo/other" if idx < 30 else "/repo/current",
                    summary="x" * 280 if idx < 34 else "special keyword alpha_target_match summary",
                    updated_at=1000 + idx,
                ),
                write_markdown=False,
                mark_consolidated=True,
            )

        stage1_prompts = []
        stage2_calls = []

        class Stage1GlobalRule:
            def generate_structured(self, **kwargs):
                stage1_prompts.append(kwargs["user_prompt"])
                return {
                    "should_retain": True,
                    "category": "preference",
                    "scope": "global",
                    "applicability": "universal",
                    "title": "Global Pref From Repo",
                    "slug": "global-pref-from-repo",
                    "workspace": "",
                    "tags": [],
                    "rollout_summary": "新增全局偏好并废除 AGY 旧规则",
                    "extracted_tips": [],
                    "extracted_preferences": ["始终使用结构化日志输出。"],
                    "superseded_slugs": [],
                    "revoked_rules": ["AGY 专属旧规则待废除"],
                }

        class UnexpectedStage2:
            def generate_structured(self, **_kwargs):
                stage2_calls.append(True)
                raise AssertionError("Stage-2 LLM should not be called on global fast path!")

        with patch("trimemory.providers.create_provider", return_value=UnexpectedStage2()):
            res = run_remember(
                instruction="记住全局偏好 alpha_target_match 并废除 AGY 专属旧规则待废除",
                workspace="/repo/current",
                source_agent="manual",
                memory_home=self.home,
                config=self.cfg,
                stage1_provider_override=Stage1GlobalRule(),
                sync_targets=False,
            )

        self.assertEqual(res["status"], "ok")
        self.assertEqual(stage2_calls, [])
        # Prompt saw AGY-only overlay rule despite source_agent="manual" and capped candidates to 20.
        self.assertIn("AGY 专属旧规则待废除", stage1_prompts[0])
        self.assertIn("alpha_target_match", stage1_prompts[0])
        cands_part = stage1_prompts[0].split("Active replaceable candidates:\n", 1)[1].split("\n\nUser instruction:", 1)[0]
        self.assertEqual(len(json.loads(cands_part)), 20)
        self.assertIn("始终使用结构化日志输出。", self.engine.get_rules("shared")["preferences"])
        self.assertNotIn("AGY 专属旧规则待废除", self.engine.get_rules("agy_only")["tips"])

    def test_remember_slow_path_releases_lock_and_retries_once_on_concurrent_change(self) -> None:
        self.engine.save_rules(tips=["Base tip"], preferences=[])

        class Stage1ProjectNote:
            def generate_structured(self, **_kwargs):
                return {
                    "should_retain": True,
                    "category": "troubleshooting",
                    "scope": "project",
                    "applicability": "universal",
                    "title": "Proj Fix",
                    "slug": "proj-fix",
                    "workspace": "/repo/proj",
                    "tags": ["proj"],
                    "rollout_summary": "Verified project troubleshooting fix.",
                    "extracted_tips": [],
                    "extracted_preferences": [],
                    "superseded_slugs": [],
                    "revoked_rules": [],
                }

        attempts = []

        class SlowStage2WithOneConflict:
            def __init__(self, home: Path):
                self._home = home

            def generate_structured(self, **_kwargs):
                attempts.append(len(attempts) + 1)
                # Lock MUST be free during slow Stage-2 call!
                with StateManager(self._home).lock("consolidate", timeout=0.5):
                    if len(attempts) == 1:
                        StorageEngine(self._home).save_rules(tips=["Base tip", "Concurrent tip"], preferences=[])
                cur_l0 = StorageEngine(self._home).read_l0_summary()
                return {
                    "updated_l0_summary": cur_l0,
                    "updated_l0_agy": cur_l0,
                    "updated_l0_codex": cur_l0,
                    "updated_l1_handbook": "# Task Group: Proj Ops\n[workspace: /repo/proj]\n\nVerified project fix.\n\n## 关联 L2 档案\n",
                    "tips_list": [],
                    "preferences_list": [],
                    "host_duplicate_l0_rules": [],
                    "demoted_l0_rules": [],
                    "changelog": f"attempt {len(attempts)}",
                }

        res = run_remember(
            instruction="记录项目排障结论",
            workspace="/repo/proj",
            source_agent="agy",
            memory_home=self.home,
            config=self.cfg,
            stage1_provider_override=Stage1ProjectNote(),
            stage2_provider_override=SlowStage2WithOneConflict(self.home),
            sync_targets=False,
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(attempts, [1, 2])
        self.assertIn("Concurrent tip", self.engine.get_rules("shared")["tips"])
        self.assertIn("# Task Group: Proj Ops", self.engine.read_l1_handbook())


class CompactGroupBatchDrainAndRetryTests(_IsolatedPipelineSandbox):
    def test_compact_group_splits_oversized_section_preserves_refs_and_updates_l0_routes(self) -> None:
        r1 = self.engine.upsert_record(
            MemoryRecord(
                id="agy-r1",
                slug="locale-overlay",
                source_agent="agy",
                category="note",
                title="Locale Overlay",
                workspace="/repo/client-i18n",
                applicability="agy_only",
                summary="Locale overlay note",
            ),
            write_markdown=True,
            mark_consolidated=True,
        )
        r2 = self.engine.upsert_record(
            MemoryRecord(
                id="agy-r2",
                slug="mail-skill",
                source_agent="agy",
                category="runbook",
                title="Mail Skill",
                workspace="/repo/client-i18n",
                applicability="agy_only",
                summary="Mail skill runbook",
                source_file="runbooks/mail-skill/SKILL.md",
            ),
            write_markdown=True,
            mark_consolidated=True,
        )

        frozen_prose = "Untouched sibling group prose that must remain byte-for-byte identical."
        oversized_prose = ("Antigravity 汉化与邮件长篇细节记录。" * 60) + "\n"
        l0_init = (
            "## User preferences\n\n## General Tips\n- 保持原子更新。\n\n"
            "## What's in Memory\n"
            "### 客户端定制 (`/repo/client-i18n`)\n"
            "- L1 `MEMORY.md` → `# Task Group: Antigravity 巨型综合章节`（`agy_only`）、`# Task Group: Frozen Group`\n"
        )
        l1_init = (
            "# Task Group: Antigravity 巨型综合章节\n"
            "[workspace: /repo/client-i18n]\n"
            "[applicability: agy_only]\n\n"
            f"{oversized_prose}\n"
            "## 关联 L2 档案\n"
            f"- 核心手册：`{r2.source_file}`\n"
            f"- 笔记与磁盘复盘：`{r1.source_file}`\n\n"
            "# Task Group: Frozen Group\n"
            "[workspace: /repo/frozen]\n\n"
            f"{frozen_prose}\n\n"
            "## 关联 L2 档案\n"
        )
        self.engine.apply_consolidation_patch(
            ConsolidationPatch(updated_l0_summary=l0_init, updated_l1_handbook=l1_init), allow_shrink=True
        )

        # 1. Safety gate MUST reject a split that drops any active L2 reference!
        class BadDroppingSplitProvider:
            def generate_structured(self, **_kwargs):
                sub1 = "# Task Group: Antigravity 汉化子章\n[workspace: /repo/client-i18n]\n\n" + ("精炼汉化架构说明与构建校验约束。" * 18) + f"\n\n## 关联 L2 档案\n- 笔记与磁盘复盘：`{r1.source_file}`\n"
                return {
                    "updated_l0_summary": l0_init,
                    "updated_l0_agy": l0_init,
                    "updated_l0_codex": l0_init,
                    "updated_l1_handbook": sub1,
                    "tips_list": [],
                    "preferences_list": [],
                    "host_duplicate_l0_rules": [],
                    "demoted_l0_rules": [],
                    "changelog": "bad drop",
                }

        with self.assertRaises(SafetyGateError):
            run_consolidate(
                self.cfg,
                memory_home=self.home,
                compact_group="Antigravity 巨型综合章节",
                provider_override=BadDroppingSplitProvider(),
                sync_targets=False,
            )

        # 2. Valid split into 2 chapters (>= 200 chars each, >= 30% total, 100% refs preserved) succeeds with dirty_count == 0!
        class ValidSplitProvider:
            def generate_structured(self, **_kwargs):
                sub_a = (
                    "# Task Group: Antigravity 客户端汉化与压缩桥接\n"
                    "[workspace: /repo/client-i18n]\n\n"
                    + ("汉化词表解耦与编译期嵌入核心约束说明。" * 16)
                    + f"\n\n## 关联 L2 档案\n- 笔记与磁盘复盘：`{r1.source_file}`\n"
                )
                sub_b = (
                    "# Task Group: Antigravity Apple Mail 静默技能\n"
                    "[workspace: /repo/client-i18n]\n\n"
                    + ("后台无焦点读取本地邮件与验证码提取规范。" * 16)
                    + f"\n\n## 关联 L2 档案\n- 核心手册：`{r2.source_file}`\n"
                )
                return {
                    "updated_l0_summary": l0_init,
                    "updated_l0_agy": l0_init,
                    "updated_l0_codex": l0_init,
                    "updated_l1_handbook": sub_a + "\n" + sub_b,
                    "tips_list": [],
                    "preferences_list": [],
                    "host_duplicate_l0_rules": [],
                    "demoted_l0_rules": [],
                    "changelog": "split oversized group into two focused groups",
                }

        res = run_consolidate(
            self.cfg,
            memory_home=self.home,
            compact_group="Antigravity 巨型综合章节",
            provider_override=ValidSplitProvider(),
            sync_targets=False,
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(
            res["replacement_groups"],
            ["Antigravity 客户端汉化与压缩桥接", "Antigravity Apple Mail 静默技能"],
        )
        new_l1 = self.engine.read_l1_handbook()
        self.assertNotIn("# Task Group: Antigravity 巨型综合章节", new_l1)
        self.assertIn("# Task Group: Antigravity 客户端汉化与压缩桥接", new_l1)
        self.assertIn("# Task Group: Antigravity Apple Mail 静默技能", new_l1)
        self.assertIn(frozen_prose, new_l1)
        # Inherited `agy_only` applicability and repointed L0 references cleanly pass hierarchy audit!
        new_l0 = self.engine.read_l0_summary("shared")
        self.assertIn("`# Task Group: Antigravity 客户端汉化与压缩桥接`（`agy_only`）", new_l0)
        self.assertIn("`# Task Group: Antigravity Apple Mail 静默技能`（`agy_only`）", new_l0)
        audit = self.engine.audit_hierarchy()
        self.assertEqual(audit["dangling_l0_groups"], [])
        self.assertEqual(audit["dangling_l1_refs"], [])
        old_group_rows = [
            r for r in self.engine.list_records(status="all", category="task_group")
            if r.title == "Antigravity 巨型综合章节"
        ]
        self.assertEqual(len(old_group_rows), 1)
        self.assertEqual(old_group_rows[0].is_active, 0)
        self.assertEqual(old_group_rows[0].clean_status, "superseded")

    def test_consolidate_multi_batch_drain_and_bounded_conflict_retry(self) -> None:
        # Insert 2 large dirty records (~50,000 chars each -> > 80,000 single-batch cap)
        for idx in range(2):
            self.engine.upsert_record(
                MemoryRecord(
                    id=f"big-{idx}",
                    slug=f"big-{idx}",
                    source_agent="manual",
                    category="note",
                    title=f"Big {idx}",
                    workspace="/repo/big",
                    summary=f"Big summary {idx} " + ("Z" * 48000),
                    updated_at=100 + idx,
                ),
                write_markdown=False,
            )

        batch_calls = []

        class MultiBatchWithTransientConflictProvider:
            def __init__(self, home: Path):
                self._home = home

            def generate_structured(self, **_kwargs):
                batch_calls.append(len(batch_calls) + 1)
                if len(batch_calls) == 1:
                    # Simulate a concurrent scan updating `big-0` during the first Stage-2 call!
                    eng = StorageEngine(self._home)
                    cur = eng.get_record("big-0")
                    cur.updated_at += 5
                    eng.upsert_record(cur, write_markdown=False)
                l0 = StorageEngine(self._home).read_l0_summary() or "## User preferences\n\n## General Tips\n"
                return {
                    "updated_l0_summary": l0,
                    "updated_l0_agy": l0,
                    "updated_l0_codex": l0,
                    "updated_l1_handbook": "# Task Group: Big Group\n[workspace: /repo/big]\n\nConsolidated big records.\n\n## 关联 L2 档案\n",
                    "tips_list": [],
                    "preferences_list": [],
                    "host_duplicate_l0_rules": [],
                    "demoted_l0_rules": [],
                    "changelog": f"call-{len(batch_calls)}",
                }

        res = run_consolidate(
            self.cfg,
            memory_home=self.home,
            max_batches=3,
            provider_override=MultiBatchWithTransientConflictProvider(self.home),
            sync_targets=False,
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["processed_count"], 2)
        self.assertEqual(self.engine.count_dirty_records(), 0)
        # Call 1 conflicted -> Call 2 retried Batch 1 & succeeded -> Call 3 drained Batch 2!
        self.assertEqual(len(batch_calls), 3)


class HierarchyScoringAndUnscopedRoutingTests(_IsolatedPipelineSandbox):
    def test_deinflated_topic_scoring_prevents_chinese_generic_words_beating_english_entity(self) -> None:
        l1 = (
            "# Task Group: MediaPlayer 多实例播放视频流与本地代理端口隔离\n"
            "[workspace: /Users/demo/code/mediaplayer]\n\n正文。\n\n## 关联 L2 档案\n\n"
            "# Task Group: Antigravity 客户端汉化、400K 压缩桥接与跨机同步\n"
            "[workspace: /Users/demo/code/client-i18n]\n\n正文。\n\n## 关联 L2 档案\n"
            "- 笔记与磁盘复盘：`notes/antigravity-stop-hook-audit.md`\n\n"
            "# Task Group: 单文件 HTML/SVG 动画演示与本地 HTTP 预览约定\n\n正文。\n\n## 关联 L2 档案\n"
            "- 磁盘复盘：`rollouts/canvas-svg-animation.md`\n"
        )
        groups = parse_l1_groups(l1)
        self.assertIs(TaskGroupSection, type(groups[0]))

        rec_agy = MemoryRecord(
            id="agy-iso",
            slug="antigravity-dual-account-isolation-and-hooks-cleanup",
            source_agent="agy",
            category="rollout",
            title="Antigravity 本地多实例双账号隔离机制与 Stop Hook 清理",
            workspace="",
        )
        scores = _group_topic_scores(rec_agy, groups)
        self.assertGreater(
            scores["Antigravity 客户端汉化、400K 压缩桥接与跨机同步"],
            scores["MediaPlayer 多实例播放视频流与本地代理端口隔离"],
        )

        # High-confidence unscoped record matches SVG group (`best >= 4` and `gap >= 2`)
        rec_svg = MemoryRecord(
            id="svg-1",
            slug="canvas-bicycle-svg-html-animation",
            source_agent="codex",
            category="rollout",
            title="单文件 HTML/SVG 交互动画本地 HTTP 预览",
            workspace="",
        )
        matched_title, best_s, runner_s = match_unscoped_task_group(rec_svg, groups)
        self.assertEqual(matched_title, "单文件 HTML/SVG 动画演示与本地 HTTP 预览约定")
        self.assertGreaterEqual(best_s, 4)
        self.assertGreaterEqual(best_s - runner_s, 2)

        # Ambiguous / weak unscoped chatter returns None
        rec_vague = MemoryRecord(
            id="vague-1",
            slug="random-chat-notes",
            source_agent="agy",
            category="rollout",
            title="随便聊聊今天天气",
            workspace="",
        )
        m_none, _, _ = match_unscoped_task_group(rec_vague, groups)
        self.assertIsNone(m_none)

    def test_l0_bundled_subsection_decoupling_and_version_suffix_stripping(self) -> None:
        l0 = (
            "## What's in Memory\n"
            "### 客户端定制、账号支持与记忆中心 (`/Users/demo/code/trimemory`)\n"
            "- L1 `MEMORY.md` → `# Task Group: 欧区商店账户购买审核`、"
            "`# Task Group: 单文件 HTML/SVG 动画演示`、"
            "`# Task Group: 本地三级记忆中心 (trimemory) 架构`\n\n"
            "### NovaProxy 与模型网关 (`/Users/demo/code/novaproxy-2.7.40`)\n"
            "- L1 `MEMORY.md` → `# Task Group: NovaProxy 架构与上游同步`、"
            "`# Task Group: GPU 节点模型部署与本地缓存`\n"
        )
        hints = parse_l0_workspace_group_hints(l0)
        self.assertEqual(hints.get("本地三级记忆中心 (trimemory) 架构"), ["/Users/demo/code/trimemory"])
        self.assertIsNone(hints.get("欧区商店账户购买审核"))
        self.assertIsNone(hints.get("单文件 html/svg 动画演示"))
        self.assertEqual(hints.get("novaproxy 架构与上游同步"), ["/Users/demo/code/novaproxy-2.7.40"])
        self.assertIsNone(hints.get("gpu 节点模型部署与本地缓存"))

        l1 = (
            "# Task Group: NovaProxy 架构与上游同步\n\n正文。\n\n## 关联 L2 档案\n\n"
            "# Task Group: 其他项目\n[workspace: /Users/demo/code/other]\n\n正文。\n\n## 关联 L2 档案\n"
        )
        groups = parse_l1_groups(l1)
        # Upgraded checkout directory `novaproxy-2.9.0` routes via version-suffix stripping + topic corroboration!
        rec_ver = MemoryRecord(
            id="nvx-up",
            slug="upstream-merge",
            source_agent="codex",
            category="note",
            title="上游同步检查",
            workspace="/tmp/worktrees/novaproxy-2.9.0",
        )
        self.assertEqual(match_task_group_for_record(rec_ver, groups, hints), "NovaProxy 架构与上游同步")

    def test_stage2_auto_attaches_high_confidence_unscoped_dirty_record(self) -> None:
        l1 = (
            "# Task Group: 单文件 HTML/SVG 动画演示与本地 HTTP 预览约定\n\n"
            + ("单文件 HTML 与 SVG 动画交互预览基准说明。" * 10)
            + "\n\n## 关联 L2 档案\n- 磁盘复盘：`rollouts/canvas-svg-animation.md`\n\n"
            "# Task Group: 边缘节点运维与线路诊断\n[workspace: /Users/demo/doc/edge]\n\n"
            + ("边缘节点与防火墙配置说明。" * 10)
            + "\n\n## 关联 L2 档案\n"
        )
        self.engine.apply_consolidation_patch(
            ConsolidationPatch(updated_l0_summary="## User preferences\n\n## General Tips\n", updated_l1_handbook=l1),
            allow_shrink=True,
        )
        unscoped_svg = self.engine.upsert_record(
            MemoryRecord(
                id="unscoped-svg-dirty",
                slug="canvas-bicycle-svg-html-animation",
                source_agent="codex",
                category="rollout",
                title="单文件 HTML/SVG 鹈鹕动画 HTTP 预览",
                workspace="",
                summary="Verified SVG animation preview.",
            ),
            write_markdown=True,
        )

        class OmitRefProvider:
            def generate_structured(self, **_kwargs):
                return {
                    "updated_l0_summary": "## User preferences\n\n## General Tips\n",
                    "updated_l0_agy": "## User preferences\n\n## General Tips\n",
                    "updated_l0_codex": "## User preferences\n\n## General Tips\n",
                    "updated_l1_handbook": "",
                    "tips_list": [],
                    "preferences_list": [],
                    "host_duplicate_l0_rules": [],
                    "demoted_l0_rules": [],
                    "changelog": "auto attach unscoped",
                }

        res = run_consolidate(self.cfg, memory_home=self.home, provider_override=OmitRefProvider(), sync_targets=False)
        self.assertEqual(res["status"], "ok")
        svg_sec, edge_sec = self.engine.read_l1_handbook().split("# Task Group: 边缘节点运维与线路诊断", 1)
        self.assertIn(unscoped_svg.source_file, svg_sec)
        self.assertNotIn(unscoped_svg.source_file, edge_sec)


class DryRunAndOfflineEvalHarnessTests(_IsolatedPipelineSandbox):
    def test_consolidate_dry_run_and_offline_eval_harness_are_zero_side_effect(self) -> None:
        init_l0 = "## User preferences\n- 保持简洁。\n\n## General Tips\n- 遵循沙盒隔离。\n"
        init_l1 = (
            "# Task Group: Eval Demo\n"
            "[workspace: /repo/eval]\n\n"
            + ("原始章节架构与验证约束基线正文。" * 15)
            + "\n\n## 关联 L2 档案\n"
        )
        self.engine.apply_consolidation_patch(
            ConsolidationPatch(updated_l0_summary=init_l0, updated_l1_handbook=init_l1), allow_shrink=True
        )
        # Create a second consolidation so `index/.backups/` has a real timestamped snapshot set!
        dirty_rec = self.engine.upsert_record(
            MemoryRecord(
                id="eval-note-1",
                slug="eval-note-1",
                source_agent="agy",
                category="note",
                title="Eval Note",
                workspace="/repo/eval",
                summary="New verified eval finding.",
            ),
            write_markdown=True,
        )

        class PreviewProvider:
            def generate_structured(self, **_kwargs):
                new_l0 = init_l0.rstrip() + "\n- 新增跨项目工程规则。\n"
                new_l1 = (
                    "# Task Group: Eval Demo\n"
                    "[workspace: /repo/eval]\n\n"
                    + ("原始章节架构与验证约束基线正文。" * 15)
                    + "\n- 新增评估条目。\n\n## 关联 L2 档案\n"
                    f"- 笔记与磁盘复盘：`{dirty_rec.source_file}`\n"
                )
                return {
                    "updated_l0_summary": new_l0,
                    "updated_l0_agy": new_l0,
                    "updated_l0_codex": new_l0,
                    "updated_l1_handbook": new_l1,
                    "tips_list": ["新增跨项目工程规则。"],
                    "preferences_list": [],
                    "host_duplicate_l0_rules": [],
                    "demoted_l0_rules": [],
                    "changelog": "preview update",
                }

        before_l0_disk = self.engine.read_l0_summary()
        before_l1_disk = self.engine.read_l1_handbook()
        before_target_disk = self.agy_target.read_text(encoding="utf-8")

        dry = run_consolidate(
            self.cfg,
            memory_home=self.home,
            dry_run=True,
            provider_override=PreviewProvider(),
            sync_targets=True,
        )
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual(dry["processed_count"], 1)
        self.assertIn("+新增跨项目工程规则", dry["l0_diff"].replace("- ", ""))
        self.assertIn("新增评估条目", dry["l1_diff"])
        self.assertEqual(dry["changed_groups"][0]["title"], "Eval Demo")
        # Zero disk mutation & record remains unconsolidated!
        self.assertEqual(self.engine.read_l0_summary(), before_l0_disk)
        self.assertEqual(self.engine.read_l1_handbook(), before_l1_disk)
        self.assertEqual(self.agy_target.read_text(encoding="utf-8"), before_target_disk)
        self.assertIsNone(self.engine.get_record("eval-note-1").consolidated_at)

        # Run offline eval harness (including host static rule leak detection & backup_stamp replay)
        baks = list((self.home / "index" / ".backups").glob("memory.*.bak.md"))
        self.assertTrue(baks)
        stamp = baks[0].name.split(".")[1]

        class LeakyProvider:
            def generate_structured(self, **_kwargs):
                leaked_l0 = init_l0.rstrip() + "\n- Static host baseline rule for verification.\n"
                return {
                    "updated_l0_summary": leaked_l0,
                    "updated_l0_agy": leaked_l0,
                    "updated_l0_codex": leaked_l0,
                    "updated_l1_handbook": "",
                    "tips_list": ["Static host baseline rule for verification."],
                    "preferences_list": [],
                    "host_duplicate_l0_rules": [],
                    "demoted_l0_rules": [],
                    "changelog": "leak check",
                }

        eval_res = run_offline_eval(
            self.cfg,
            memory_home=self.home,
            backup_stamp=stamp,
            sample_limit=2,
            provider_override=LeakyProvider(),
        )
        self.assertEqual(eval_res["status"], "ok")
        self.assertTrue(eval_res["gate_passed"])
        self.assertEqual(eval_res["sample_count"], 1)
        self.assertGreaterEqual(eval_res["host_rule_leak_count"], 1)
        self.assertIn("l0_expanded_bytes_delta", eval_res)
        self.assertIn("narrative_retention_ratios", eval_res)
        self.assertGreaterEqual(eval_res["elapsed_ms"], 0)
        # Source home and host target files remain 100% untouched after eval!
        self.assertEqual(self.engine.read_l0_summary(), before_l0_disk)
        self.assertEqual(self.agy_target.read_text(encoding="utf-8"), before_target_disk)
        self.assertIsNone(self.engine.get_record("eval-note-1").consolidated_at)

        # Verify SafetyGateError inside eval_harness cleanly reports gate_passed=False without crashing or leaking
        class ErasingProvider:
            def generate_structured(self, **_kwargs):
                return {
                    "updated_l0_summary": "## User preferences\n\n## General Tips\n",
                    "updated_l0_agy": "## User preferences\n\n## General Tips\n",
                    "updated_l0_codex": "## User preferences\n\n## General Tips\n",
                    "updated_l1_handbook": "# Task Group: Eval Demo\n[workspace: /repo/eval]\n\nShort.\n\n## 关联 L2 档案\n",
                    "tips_list": [],
                    "preferences_list": [],
                    "host_duplicate_l0_rules": [],
                    "demoted_l0_rules": [],
                    "changelog": "erase",
                }

        failed_eval = run_offline_eval(
            self.cfg,
            memory_home=self.home,
            sample_limit=1,
            provider_override=ErasingProvider(),
        )
        self.assertFalse(failed_eval["gate_passed"])
        self.assertTrue(failed_eval["gate_error"])

    def test_cross_branch_state_signature_bridge_and_python39_ast_annotations(self) -> None:
        import ast

        # 1. Verify bridge automatically passes `sessions=`, `error=`, and calls `record_run_summary` when available
        recorded_summaries = []
        passed_sessions = []
        passed_errors = []

        orig_should_scan = StateManager.should_scan
        orig_retry_due = StateManager.scan_retry_due
        orig_mark_failed = StateManager.mark_scan_failed

        def new_should_scan(mgr, session_key: str, mtime: float, *, idle_seconds: int = 7200, now=None, sessions=None):
            passed_sessions.append(sessions is not None)
            return orig_should_scan(mgr, session_key, mtime, idle_seconds=idle_seconds, now=now)

        def new_retry_due(mgr, session_key: str, mtime: float, *, now=None, sessions=None):
            passed_sessions.append(sessions is not None)
            return orig_retry_due(mgr, session_key, mtime, now=now)

        def new_mark_failed(mgr, session_key: str, *, mtime: float, source_agent: str, source_path: str,
                            expected_unignored_at=None, retryable: bool = False, retry_after_sec=None,
                            error: str = "", _state_locked: bool = False):
            if not _state_locked:
                passed_errors.append(error)
            return orig_mark_failed(
                mgr, session_key, mtime=mtime, source_agent=source_agent, source_path=source_path,
                expected_unignored_at=expected_unignored_at, retryable=retryable,
                retry_after_sec=retry_after_sec, _state_locked=_state_locked,
            )

        def new_record_run_summary(mgr, kind: str, summary: dict, *, max_entries: int = 10):
            recorded_summaries.append((kind, summary["status"]))

        p_bad = self.root / "bridge_bad.jsonl"
        p_bad.write_text("bad", encoding="utf-8")

        class BadAdapter:
            def discover_files(self):
                return [("agy:bridge-bad", p_bad, 4000.0)]

            def parse_session(self, path: Path, **_kwargs):
                raise ValueError("bridge parse failure")

        with patch("trimemory.adapters.get_adapter", return_value=BadAdapter()), patch.object(
            StateManager, "should_scan", new_should_scan
        ), patch.object(StateManager, "scan_retry_due", new_retry_due), patch.object(
            StateManager, "mark_scan_failed", new_mark_failed
        ), patch.object(
            StateManager, "record_run_summary", new_record_run_summary, create=True
        ):
            run_scan(memory_home=self.home, config=self.cfg)

        self.assertEqual(passed_sessions, [True, True])
        self.assertEqual(passed_errors, ["bridge parse failure"])
        self.assertEqual(recorded_summaries, [("scan", "partial_failure")])

        # 2. Verify all pipeline/strategy/hierarchy/rules/sync/eval files keep Python 3.9 compatibility & future annotations
        repo_root = Path(__file__).resolve().parents[1]
        owned_files = [
            repo_root / "src/trimemory/pipelines/async_pipeline.py",
            repo_root / "src/trimemory/pipelines/active_pipeline.py",
            repo_root / "src/trimemory/strategies/three_tier.py",
            repo_root / "src/trimemory/hierarchy.py",
            repo_root / "src/trimemory/rules.py",
            repo_root / "src/trimemory/sync_targets.py",
            repo_root / "src/trimemory/eval_harness.py",
            Path(__file__).resolve(),
        ]
        for py_file in owned_files:
            src = py_file.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(py_file))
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


if __name__ == "__main__":
    unittest.main()

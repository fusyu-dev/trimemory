from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

try:
    from tests._sandbox import IsolatedMemoryTestCase
except ImportError:
    from _sandbox import IsolatedMemoryTestCase
from trimemory import output_link_audit
from trimemory.cli import main
from trimemory.config import AppConfig
from trimemory.hierarchy import L2RefItem, append_items_to_group_refs, match_task_group_for_auto_attach, parse_l1_groups
from trimemory.models import CanonicalSession, CanonicalTurn, ConsolidationPatch, MemoryRecord
from trimemory.pipelines import run_consolidate, run_scan
from trimemory.storage import StateManager, StorageEngine
from trimemory.strategies import get_strategy
from trimemory.ui import create_ui_server


class FakeSessionAdapter:
    def __init__(self, path: Path, key: str, workspace: str, text: str):
        self.path = path
        self.key = key
        self.workspace = workspace
        self.text = text

    def discover_files(self):
        return [(self.key, self.path, self.path.stat().st_mtime)]

    def parse_session(self, path: Path, unignored_at: float = 0.0) -> CanonicalSession:
        return CanonicalSession(
            session_key=self.key,
            source_agent="agy",
            raw_session_id=self.key.split(":", 1)[-1],
            workspace=self.workspace,
            source_path=str(path),
            source_mtime=path.stat().st_mtime,
            turns=[CanonicalTurn(self.text, "verified fix")],
        )


class DreamingGovernanceTests(IsolatedMemoryTestCase):
    HOME_SUBDIR = "mem_home"

    def setUp(self) -> None:
        super().setUp()
        self.cfg = AppConfig(instruction_targets=[])
        self.cfg.ingest.idle_seconds = 0
        self.engine = StorageEngine(memory_home=self.home)

    def test_passive_scan_supersedes_same_workspace_note_and_repoints_l1_while_protecting_global_rules(self) -> None:
        ws_a = "/Users/demo/workspace/code/proj-a"
        ws_b = "/Users/demo/workspace/code/proj-b"

        old_wrong = self.engine.upsert_record(
            MemoryRecord(
                id="note-wrong-a",
                slug="mt-moon-east-wrong",
                source_agent="agy",
                category="troubleshooting",
                title="错误方位记录",
                workspace=ws_a,
                summary="旧误判：入口在东侧。",
                applicability="universal",
            ),
            mark_consolidated=True,
        )
        other_ws_note = self.engine.upsert_record(
            MemoryRecord(
                id="note-other-ws",
                slug="mt-moon-east-wrong",
                source_agent="agy",
                category="note",
                title="另一项目同名记录",
                workspace=ws_b,
                summary="另一项目的无关记录。",
                applicability="universal",
            ),
            mark_consolidated=True,
        )
        protected_tip = self.engine.upsert_record(
            MemoryRecord(
                id="tip-global-guard",
                slug="global-guard",
                source_agent="manual",
                category="tip",
                title="全局受保护红线",
                workspace="",
                summary="严禁破坏生产备份",
                applicability="universal",
            ),
            mark_consolidated=True,
        )

        l0_seed = (
            "## User preferences\n- 简洁直接\n\n"
            "## General Tips\n- 严禁破坏生产备份\n\n"
            "## What's in Memory\n"
            f"### Proj A (`{ws_a}`)\n"
            "- L1 `MEMORY.md` → `# Task Group: Proj A 核心维护`\n"
        )
        l1_seed = (
            "# Task Group: Proj A 核心维护\n"
            f"[workspace: {ws_a}]\n\n"
            "项目经验正文。\n\n"
            "## 关联 L2 档案\n"
            f"- 关联文件：`{old_wrong.source_file}`\n"
        )
        self.engine.apply_consolidation_patch(ConsolidationPatch(updated_l0_summary=l0_seed, updated_l1_handbook=l1_seed))

        transcript_file = self.root / "transcript_fix.jsonl"
        transcript_file.write_text('{"step": 1}\n', encoding="utf-8")
        adapter = FakeSessionAdapter(transcript_file, "agy:sess-fix-1", ws_a, "实测核对地图后确认入口在西侧")

        seen_prompts: list[str] = []

        class ScanAndConsolidateProvider:
            def generate_structured(self, **kwargs):
                seen_prompts.append(kwargs.get("user_prompt", ""))
                if kwargs["schema_name"] == "stage1_extraction":
                    # Attempt to supersede valid same-ws note AND illegitimately target global tip + cross-ws note
                    return {
                        "should_retain": True,
                        "category": "troubleshooting",
                        "title": "修正入口方位为西侧",
                        "slug": "mt-moon-west-verified",
                        "tags": ["map"],
                        "workspace": ws_a,
                        "applicability": "universal",
                        "scope": "project",
                        "rollout_summary": "实测核对原始日志确认入口位于西侧（已核实）。",
                        "extracted_tips": [],
                        "extracted_preferences": [],
                        "superseded_slugs": ["mt-moon-east-wrong", "global-guard"],
                    }
                # Stage-2 LLM omits L2 refs in its raw output to test deterministic repointing
                return {
                    "updated_l0_summary": l0_seed,
                    "updated_l0_agy": l0_seed,
                    "updated_l0_codex": l0_seed,
                    "updated_l1_handbook": "# Task Group: Proj A 核心维护\n\n已修正入口位于西侧。\n",
                    "tips_list": ["严禁破坏生产备份"],
                    "preferences_list": ["简洁直接"],
                    "changelog": "fix orientation",
                }

        from unittest.mock import patch
        provider = ScanAndConsolidateProvider()
        with patch("trimemory.adapters.get_adapter", return_value=adapter):
            cfg = AppConfig(instruction_targets=[])
            cfg.ingest.enabled_adapters = ["agy"]
            cfg.ingest.idle_seconds = 0
            scan_res = run_scan(memory_home=self.home, config=cfg, provider_override=provider)

        self.assertEqual(scan_res["written"], 1)
        # Candidate list injected into Stage-1 prompt contains same-workspace note, not global tip or other workspace
        self.assertIn("note-wrong-a", seen_prompts[0])
        self.assertNotIn("tip-global-guard", seen_prompts[0])
        self.assertNotIn("note-other-ws", seen_prompts[0])

        new_rec = self.engine.get_record("agy:sess-fix-1")
        self.assertIsNotNone(new_rec)
        self.assertEqual(new_rec.transcript_path, str(transcript_file))

        cons_res = run_consolidate(memory_home=self.home, config=self.cfg, provider_override=provider, sync_targets=False)
        self.assertEqual(cons_res["status"], "ok")

        # Same-workspace wrong note is deactivated and removed from FTS search
        self.assertEqual(self.engine.get_record("note-wrong-a").is_active, 0)
        self.assertEqual(self.engine.get_record("note-wrong-a").clean_status, "superseded")
        self.assertEqual(self.engine.search("旧误判"), [])

        # Cross-workspace note with identical slug AND global tip MUST remain untouched!
        self.assertEqual(self.engine.get_record("note-other-ws").is_active, 1)
        self.assertEqual(self.engine.get_record("tip-global-guard").is_active, 1)
        self.assertIn("严禁破坏生产备份", self.engine.read_l0_summary("shared"))

        # L1 reference was deterministically repointed from old_wrong.source_file to new_rec.source_file
        updated_l1 = self.engine.read_l1_handbook()
        self.assertNotIn(old_wrong.source_file, updated_l1)
        self.assertIn(new_rec.source_file, updated_l1)

    def test_transcript_backfill_does_not_rewrite_or_dirty_existing_markdown(self) -> None:
        rec = self.engine.upsert_record(
            MemoryRecord(
                id="agy:hist-123",
                slug="hist-note",
                source_agent="agy",
                category="note",
                title="历史笔记",
                workspace="/Users/demo/proj",
                summary="既有内容不变",
            ),
            mark_consolidated=True,
        )
        md_path = self.home / rec.source_file
        before_bytes = md_path.read_bytes()
        before_sha = hashlib.sha256(before_bytes).hexdigest()

        state = StateManager(memory_home=self.home)
        state.mark_extracted(
            "agy:hist-123",
            mtime=100.0,
            source_agent="agy",
            source_path="/tmp/mock_transcript.jsonl",
            workspace="/Users/demo/proj",
            record_id="agy:hist-123",
            source_file=rec.source_file,
        )

        # Re-open StorageEngine to trigger silent SQLite backfill
        reopened = StorageEngine(memory_home=self.home)
        loaded = reopened.get_record("agy:hist-123")
        self.assertEqual(loaded.transcript_path, "/tmp/mock_transcript.jsonl")
        self.assertEqual(reopened.count_dirty_records(), 0)
        self.assertEqual(hashlib.sha256(md_path.read_bytes()).hexdigest(), before_sha)

        # Reindex preserves backfilled transcript_path without marking record dirty
        reopened.reindex_from_markdown()
        self.assertEqual(reopened.count_dirty_records(), 0)
        self.assertEqual(reopened.get_record("agy:hist-123").transcript_path, "/tmp/mock_transcript.jsonl")
        self.assertEqual(hashlib.sha256(md_path.read_bytes()).hexdigest(), before_sha)

    def test_audit_and_repair_dangling_links_paired_db_refs_and_shared_parent_orphans(self) -> None:
        # Shared parent `/Users/demo/code` with two distinct sub-repos `CapturePad` and `SysMonitor`
        l0 = (
            "## User preferences\n\n## General Tips\n\n## What's in Memory\n"
            "### 桌面项目 (`/Users/demo/code`)\n"
            "- L1 `MEMORY.md` → `# Task Group: SysMonitor 菜单栏监控`、`# Task Group: CapturePad 录屏工具栏`\n"
        )
        dead_rec = self.engine.upsert_record(
            MemoryRecord(
                id="dead-sql-id",
                slug="dead-sql-slug",
                source_agent="codex",
                category="rollout",
                title="已停用旧复盘",
                workspace="/Users/demo/code/SysMonitor",
                summary="过时内容",
                is_active=0,
                clean_status="superseded",
            ),
            write_markdown=False,
            mark_consolidated=True,
        )
        live_orphan = self.engine.upsert_record(
            MemoryRecord(
                id="orphan-capturepad",
                slug="capturepad-clipboard-fix",
                source_agent="agy",
                category="rollout",
                title="CapturePad 剪贴板修复",
                workspace="/Users/demo/code/CapturePad",
                summary="已验证剪贴板写入。",
            ),
            mark_consolidated=True,
        )
        keep_status = self.engine.upsert_record(
            MemoryRecord(
                id="keep-sysmon-id",
                slug="sysmon-helper-ok",
                source_agent="codex",
                category="rollout",
                title="SysMonitor 正常复盘",
                workspace="/Users/demo/code/SysMonitor",
                summary="有效复盘。",
            ),
            write_markdown=False,
            mark_consolidated=True,
        )

        bloated_body = "核心架构说明。" * 650  # > 4000 chars narrative
        l1 = (
            "# Task Group: SysMonitor 菜单栏监控\n\n"
            f"{bloated_body}\n\n"
            "## 关联 L2 档案\n"
            "- 磁盘复盘：`notes/non-existent-ghost.md`\n"
            f'- SQLite 复盘（用 `trimemory show "<id-or-slug>"` 读取）：`{dead_rec.slug}` (`{dead_rec.id}`)、`{keep_status.slug}` (`{keep_status.id}`)\n\n'
            "# Task Group: CapturePad 录屏工具栏\n\n"
            "短小精悍的正文。\n"
        )
        self.engine.apply_consolidation_patch(ConsolidationPatch(updated_l0_summary=l0, updated_l1_handbook=l1))

        audit_before = self.engine.audit_hierarchy(group_char_warn=4000)
        self.assertFalse(audit_before["healthy"])
        self.assertEqual(len(audit_before["dangling_l1_refs"]), 2)
        self.assertEqual(audit_before["orphan_project_count"], 1)
        self.assertEqual(audit_before["attachable_orphan_count"], 1)
        self.assertEqual(audit_before["orphan_records"][0]["suggested_group"], "CapturePad 录屏工具栏")
        self.assertEqual([g["title"] for g in audit_before["bloated_groups"]], ["SysMonitor 菜单栏监控"])

        # Run CLI `trimemory audit --fix`
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(["--home", str(self.home), "audit", "--fix"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["repair"]["changed"])
        self.assertTrue(payload["audit"]["healthy"])

        fixed_l1 = self.engine.read_l1_handbook()
        self.assertNotIn("non-existent-ghost.md", fixed_l1)
        self.assertNotIn(dead_rec.id, fixed_l1)
        # Valid sibling ref on the same line MUST remain intact
        self.assertIn(f"`{keep_status.slug}` (`{keep_status.id}`)", fixed_l1)
        # Orphan CapturePad record was attached to CapturePad group, not SysMonitor group
        self.assertIn(live_orphan.source_file, fixed_l1)

    def test_recall_boost_ranking_hot_candidates_and_ui_audit_endpoints(self) -> None:
        cold = self.engine.upsert_record(
            MemoryRecord(
                id="rec-cold",
                slug="proxy-latency-check-a",
                source_agent="agy",
                category="note",
                title="代理延迟排障笔记 A",
                workspace="/Users/demo/net",
                summary="使用 en0 物理网卡测试跨境延迟数据。",
                created_at=int(time.time()) - 40 * 86400,
            ),
            mark_consolidated=True,
        )
        hot = self.engine.upsert_record(
            MemoryRecord(
                id="rec-hot",
                slug="proxy-latency-check-b",
                source_agent="agy",
                category="note",
                title="代理延迟排障笔记 B",
                workspace="/Users/demo/net",
                summary="使用 en0 物理网卡测试跨境延迟数据。",
                transcript_path="/tmp/sess_hot.jsonl",
            ),
            mark_consolidated=True,
        )
        # Simulate 4 recalls via `show`
        for _ in range(4):
            self.engine.get_record(hot.id, bump_recall=True)

        hits = self.engine.search("物理网卡 跨境延迟", workspace="/Users/demo/net")
        self.assertGreaterEqual(len(hits), 2)
        self.assertEqual(hits[0].id, hot.id)
        self.assertGreater(hits[0].score, hits[1].score)

        # CLI compact search exposes recall_count and transcript_path
        sbuf = io.StringIO()
        with contextlib.redirect_stdout(sbuf):
            self.assertEqual(main(["--home", str(self.home), "search", "物理网卡"]), 0)
        sdata = json.loads(sbuf.getvalue())
        self.assertEqual(sdata["memories"][0]["id"], hot.id)
        self.assertEqual(sdata["memories"][0]["recall_count"], 4)
        self.assertEqual(sdata["memories"][0]["transcript_path"], "/tmp/sess_hot.jsonl")

        stats = self.engine.stats()
        self.assertEqual(stats["recalled_count"], 1)
        self.assertEqual(stats["total_recalls"], 4)
        self.assertEqual(stats["cold_l2_count"], 1)
        audit = self.engine.audit_hierarchy()
        self.assertEqual(audit["hot_unpromoted"][0]["id"], hot.id)

        # Verify UI `/api/audit` and `/api/actions/audit-fix` endpoints
        server = create_ui_server(memory_home=self.home, port=0, config=self.cfg)
        port = server.server_address[1]
        import threading
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/audit",
            headers={"Host": f"127.0.0.1:{port}"},
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            ui_audit = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(ui_audit["top_recalled"][0]["id"], hot.id)

        fix_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/actions/audit-fix",
            data=b"{}",
            method="POST",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(fix_req, timeout=3) as resp:
            fix_payload = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(fix_payload["status"], "ok")

    def test_stage1_contract_includes_evidence_and_temporal_boundary_guidance(self) -> None:
        strategy = get_strategy("three_tier")
        session = CanonicalSession("agy:1", "agy", "1", "/tmp/demo", "/tmp/t.jsonl", 1.0, [CanonicalTurn("q", "a")])
        req = strategy.build_stage1_request(session)
        self.assertIn("concrete evidence", req.system_prompt)
        self.assertIn("confirmed facts from open items", req.system_prompt)
        self.assertIn("superseded_slugs", req.system_prompt)
        strategy.set_language("zh")
        req_zh = strategy.build_stage1_request(session)
        self.assertIn("验证依据", req_zh.system_prompt)
        self.assertIn("待后续确认", req_zh.system_prompt)
        strategy.set_language("auto")

    def test_passive_supersession_never_revokes_l0_shared_or_client_only_rules(self) -> None:
        ws = "/Users/demo/workspace/code/proj-rules"
        self.engine.save_rules(tips=["共享受保护红线"], preferences=[])
        self.engine.save_rules(tips=["AGY专属受保护红线"], preferences=[], view="agy_only")

        # Old project note whose summary matches a protected L0 rule
        old_shared_note = self.engine.upsert_record(
            MemoryRecord(
                id="note-has-shared-rule",
                slug="note-shared-rule",
                source_agent="agy",
                category="note",
                title="共享受保护红线",
                workspace=ws,
                summary="共享受保护红线",
                applicability="universal",
            ),
            mark_consolidated=True,
        )
        old_agy_note = self.engine.upsert_record(
            MemoryRecord(
                id="note-has-agy-rule",
                slug="note-agy-rule",
                source_agent="agy",
                category="note",
                title="AGY专属受保护红线",
                workspace=ws,
                summary="AGY专属受保护红线",
                applicability="agy_only",
            ),
            mark_consolidated=True,
        )
        # Passive scan record superseding both project notes
        self.engine.upsert_record(
            MemoryRecord(
                id="agy:passive-update",
                slug="proj-updated-note",
                source_agent="agy",
                category="troubleshooting",
                title="更新后的项目排障结论",
                workspace=ws,
                summary="仅更新项目排障细节。",
                raw_memory=json.dumps({
                    "should_retain": True,
                    "category": "troubleshooting",
                    "scope": "project",
                    "workspace": ws,
                    "applicability": "agy_only",
                    "rollout_summary": "仅更新项目排障细节。",
                    "superseded_slugs": [old_shared_note.slug, old_agy_note.slug],
                }, ensure_ascii=False),
                applicability="agy_only",
                updated_at=int(time.time()) + 5,
            ),
            mark_consolidated=False,
        )

        class MinimalStage2Provider:
            def generate_structured(self, **_kwargs):
                return {
                    "updated_l0_summary": "## User preferences\n\n## General Tips\n- 共享受保护红线\n",
                    "updated_l0_agy": "## User preferences\n\n## General Tips\n- 共享受保护红线\n",
                    "updated_l0_codex": "## User preferences\n\n## General Tips\n- 共享受保护红线\n",
                    "updated_l1_handbook": f"# Task Group: Proj Rules\n[workspace: {ws}]\n\n正文。\n",
                    "tips_list": ["共享受保护红线"],
                    "preferences_list": [],
                    "changelog": "passive l2 update",
                }

        res = run_consolidate(
            memory_home=self.home,
            config=self.cfg,
            provider_override=MinimalStage2Provider(),
            sync_targets=False,
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(self.engine.get_record(old_shared_note.id).is_active, 0)
        self.assertEqual(self.engine.get_record(old_agy_note.id).is_active, 0)
        # Neither shared nor agy_only L0 rule was revoked!
        self.assertIn("共享受保护红线", self.engine.get_rules("shared")["tips"])
        self.assertIn("AGY专属受保护红线", self.engine.get_rules("agy")["tips"])

    def test_non_task_group_h1_sections_and_trimemory_prefixed_slugs_preserved(self) -> None:
        ws = "/Users/demo/workspace/code/trimemory"
        rec = self.engine.upsert_record(
            MemoryRecord(
                id="sql-tm-1",
                slug="trimemory-lock-order",
                source_agent="codex",
                category="rollout",
                title="TriMemory 锁序复盘",
                workspace=ws,
                summary="锁序为 consolidate -> state -> storage -> consolidation。",
            ),
            write_markdown=False,
            mark_consolidated=True,
        )
        l0 = (
            "## User preferences\n\n## General Tips\n\n## What's in Memory\n"
            f"### 记忆中心 (`{ws}`)\n"
            "- L1 `MEMORY.md` → `# Task Group: 本地三级记忆中心 (trimemory)`\n"
        )
        l1 = (
            "# Memory Handbook\n\n导言段落。\n\n"
            "# Task Group: 本地三级记忆中心 (trimemory)\n\n"
            "正文。\n\n"
            "## 关联 L2 档案\n"
            "- 失效死链：`notes/missing-dead.md`\n\n"
            "# Appendix: 手工附录章节\n\n"
            "这里的一级附录内容绝不能在修复或挂载时丢失！\n"
        )
        self.engine.apply_consolidation_patch(ConsolidationPatch(updated_l0_summary=l0, updated_l1_handbook=l1))

        rep1 = self.engine.repair_hierarchy_links()
        self.assertTrue(rep1["changed"])
        after1 = self.engine.read_l1_handbook()
        self.assertIn("# Memory Handbook", after1)
        self.assertIn("# Appendix: 手工附录章节", after1)
        self.assertIn("这里的一级附录内容绝不能在修复或挂载时丢失！", after1)
        self.assertIn(f"`{rec.slug}` (`{rec.id}`)", after1)
        self.assertNotIn("missing-dead.md", after1)

        # Second pass MUST be strictly idempotent (`trimemory-*` slug recognized as already linked!)
        audit2 = self.engine.audit_hierarchy()
        self.assertTrue(audit2["healthy"])
        self.assertEqual(audit2["orphan_project_count"], 0)
        rep2 = self.engine.repair_hierarchy_links()
        self.assertFalse(rep2["changed"])
        self.assertEqual(self.engine.read_l1_handbook(), after1)

    def test_same_batch_dirty_supersession_cross_ws_same_slug_and_paired_id_protection(self) -> None:
        ws_a = "/Users/demo/code/alpha"
        ws_b = "/Users/demo/code/beta"
        now = int(time.time())

        # Both old_a and new_a are dirty in the SAME batch before daily consolidation!
        old_a = self.engine.upsert_record(
            MemoryRecord(
                id="dirty-old-a",
                slug="same-bug",
                source_agent="agy",
                category="troubleshooting",
                title="Alpha 旧误判",
                workspace=ws_a,
                summary="Alpha 旧误判",
                updated_at=now - 20,
            ),
            write_markdown=False,
            mark_consolidated=False,
        )
        new_a = self.engine.upsert_record(
            MemoryRecord(
                id="dirty-new-a",
                slug="alpha-fixed",
                source_agent="agy",
                category="troubleshooting",
                title="Alpha 新修复",
                workspace=ws_a,
                summary="Alpha 新修复",
                raw_memory=json.dumps({"superseded_slugs": ["same-bug"]}),
                updated_at=now - 10,
            ),
            mark_consolidated=False,
        )
        # Concurrent project B also replaces its own `same-bug`, plus keeps a valid codex paired ref with slug `same-bug`
        old_b = self.engine.upsert_record(
            MemoryRecord(
                id="dirty-old-b",
                slug="same-bug",
                source_agent="agy",
                category="troubleshooting",
                title="Beta 旧误判",
                workspace=ws_b,
                summary="Beta 旧误判",
                updated_at=now - 20,
            ),
            write_markdown=False,
            mark_consolidated=False,
        )
        new_b = self.engine.upsert_record(
            MemoryRecord(
                id="dirty-new-b",
                slug="beta-fixed",
                source_agent="agy",
                category="troubleshooting",
                title="Beta 新修复",
                workspace=ws_b,
                summary="Beta 新修复",
                raw_memory=json.dumps({"superseded_slugs": ["same-bug"]}),
                updated_at=now - 5,
            ),
            mark_consolidated=False,
        )
        valid_codex_same_slug = self.engine.upsert_record(
            MemoryRecord(
                id="valid-codex-id",
                slug="same-bug",
                source_agent="codex",
                category="rollout",
                title="Beta 有效 Codex 同名记录",
                workspace=ws_b,
                summary="依然有效",
                applicability="codex_only",
            ),
            write_markdown=False,
            mark_consolidated=True,
        )

        l1_seed = (
            f"# Task Group: Alpha\n[workspace: {ws_a}]\n\n正文。\n\n## 关联 L2 档案\n"
            f"- SQLite 复盘：`same-bug` (`{old_a.id}`)\n\n"
            f"# Task Group: Beta\n[workspace: {ws_b}]\n\n正文。\n\n## 关联 L2 档案\n"
            f"- SQLite 复盘：`same-bug` (`{old_b.id}`)、`same-bug` (`{valid_codex_same_slug.id}`)\n"
        )
        self.engine.apply_consolidation_patch(ConsolidationPatch(
            updated_l0_summary="## User preferences\n\n## General Tips\n",
            updated_l1_handbook=l1_seed,
        ))

        class EchoProvider:
            def generate_structured(self, **_kwargs):
                return {
                    "updated_l0_summary": "## User preferences\n\n## General Tips\n",
                    "updated_l1_handbook": f"# Task Group: Alpha\n[workspace: {ws_a}]\n\n正文。\n\n# Task Group: Beta\n[workspace: {ws_b}]\n\n正文。\n",
                    "tips_list": [],
                    "preferences_list": [],
                    "changelog": "batch",
                }

        run_consolidate(memory_home=self.home, config=self.cfg, provider_override=EchoProvider(), sync_targets=False)
        self.assertEqual(self.engine.get_record(old_a.id).is_active, 0)
        self.assertEqual(self.engine.get_record(old_b.id).is_active, 0)
        self.assertEqual(self.engine.get_record(new_a.id).is_active, 1)
        self.assertEqual(self.engine.get_record(new_b.id).is_active, 1)
        self.assertEqual(self.engine.get_record(valid_codex_same_slug.id).is_active, 1)

        final_l1 = self.engine.read_l1_handbook()
        alpha_sec, beta_sec = final_l1.split("# Task Group: Beta", 1)
        # Alpha group points ONLY to new_a, Beta group points ONLY to new_b AND preserves valid_codex_same_slug!
        self.assertIn(new_a.source_file, alpha_sec)
        self.assertNotIn(new_b.source_file, alpha_sec)
        self.assertIn(new_b.source_file, beta_sec)
        self.assertNotIn(new_a.source_file, beta_sec)
        self.assertIn(f"`same-bug` (`{valid_codex_same_slug.id}`)", beta_sec)

    def test_applicability_and_broad_root_guards_in_orphan_attachment_and_repoint(self) -> None:
        home_ws = str(Path.home())
        sub_ws = str(Path.home() / "unrelated-random-project")

        # Broad root `$HOME` group must NOT swallow unrelated sub-projects
        agy_orphan = self.engine.upsert_record(
            MemoryRecord(
                id="orphan-agy-only",
                slug="agy-private-note",
                source_agent="agy",
                category="note",
                title="AGY 专属孤岛",
                workspace="/Users/demo/client-cfg",
                applicability="agy_only",
                summary="仅 AGY 适用",
            ),
            mark_consolidated=True,
        )
        unrelated_orphan = self.engine.upsert_record(
            MemoryRecord(
                id="orphan-unrelated",
                slug="random-proj-note",
                source_agent="agy",
                category="note",
                title="无关子目录项目",
                workspace=sub_ws,
                summary="不应挂入宽泛主目录章节",
            ),
            mark_consolidated=True,
        )
        inactive_agy = self.engine.upsert_record(
            MemoryRecord(
                id="old-agy-rec",
                slug="shared-slug",
                source_agent="agy",
                category="note",
                title="已停用 AGY 记录",
                workspace="/Users/demo/dual",
                applicability="agy_only",
                summary="旧 AGY",
                is_active=0,
                clean_status="superseded",
            ),
            write_markdown=False,
            mark_consolidated=True,
        )
        live_codex_same_slug = self.engine.upsert_record(
            MemoryRecord(
                id="live-codex-rec",
                slug="shared-slug",
                source_agent="codex",
                category="note",
                title="活跃 Codex 同名记录",
                workspace="/Users/demo/dual",
                applicability="codex_only",
                summary="仅 Codex",
            ),
            mark_consolidated=True,
        )

        l1 = (
            "# Task Group: Codex 专属配置\n"
            "[workspace: /Users/demo/client-cfg]\n"
            "[applicability: codex_only]\n\n正文。\n\n"
            "# Task Group: AGY 专属章节\n"
            "[workspace: /Users/demo/dual]\n"
            "[applicability: agy_only]\n\n正文。\n\n"
            "## 关联 L2 档案\n"
            f"- SQLite 复盘：`shared-slug` (`{inactive_agy.id}`)\n\n"
            "# Task Group: 主目录宽泛章节\n"
            f"[workspace: {home_ws}]\n\n正文。\n"
        )
        self.engine.apply_consolidation_patch(ConsolidationPatch(
            updated_l0_summary="## User preferences\n\n## General Tips\n",
            updated_l1_handbook=l1,
        ))

        audit = self.engine.audit_hierarchy()
        by_id = {o["id"]: o for o in audit["orphan_records"]}
        # agy_only orphan must NOT suggest codex_only group; broad `$HOME` group must NOT match unrelated repo
        self.assertIsNone(by_id[agy_orphan.id]["suggested_group"])
        self.assertIsNone(by_id[unrelated_orphan.id]["suggested_group"])

        rep = self.engine.repair_hierarchy_links()
        self.assertTrue(rep["changed"])
        # Inactive agy_only ref was removed, NOT repointed to incompatible codex_only record!
        self.assertEqual(rep["repointed"], [])
        fixed_l1 = self.engine.read_l1_handbook()
        self.assertNotIn(live_codex_same_slug.source_file, fixed_l1.split("# Task Group: 主目录宽泛章节")[0])

    def test_transitive_chain_a_b_c_and_same_second_lexicographic_order(self) -> None:
        ws = "/Users/demo/code/chain-proj"
        ts = int(time.time())

        # Same-second lexicographically earlier ID `a-final-c` superseding `m-mid-b` which supersedes `z-root-a`
        rec_a = self.engine.upsert_record(
            MemoryRecord(
                id="z-root-a",
                slug="step-a",
                source_agent="agy",
                category="troubleshooting",
                title="初代错误结论 A",
                workspace=ws,
                summary="结论 A",
                updated_at=ts,
            ),
            write_markdown=False,
            mark_consolidated=True,
        )
        rec_b = self.engine.upsert_record(
            MemoryRecord(
                id="m-mid-b",
                slug="step-b",
                source_agent="agy",
                category="troubleshooting",
                title="过渡结论 B",
                workspace=ws,
                summary="结论 B",
                raw_memory=json.dumps({"superseded_slugs": ["step-a"]}),
                updated_at=ts,
            ),
            write_markdown=False,
            mark_consolidated=False,
        )
        rec_c = self.engine.upsert_record(
            MemoryRecord(
                id="a-final-c",
                slug="step-c",
                source_agent="agy",
                category="troubleshooting",
                title="最终核实结论 C",
                workspace=ws,
                summary="结论 C",
                raw_memory=json.dumps({"superseded_slugs": ["step-b"]}),
                updated_at=ts,
            ),
            mark_consolidated=False,
        )

        l1_seed = (
            f"# Task Group: Chain Proj\n[workspace: {ws}]\n\n正文。\n\n"
            f"## 关联 L2 档案\n- SQLite 复盘：`step-a` (`{rec_a.id}`)\n"
        )
        self.engine.apply_consolidation_patch(ConsolidationPatch(
            updated_l0_summary="## User preferences\n\n## General Tips\n",
            updated_l1_handbook=l1_seed,
        ))

        class ChainProvider:
            def generate_structured(self, **_kwargs):
                return {
                    "updated_l0_summary": "## User preferences\n\n## General Tips\n",
                    "updated_l1_handbook": f"# Task Group: Chain Proj\n[workspace: {ws}]\n\n最新结论 C。\n",
                    "tips_list": [],
                    "preferences_list": [],
                    "changelog": "chain a->b->c",
                }

        run_consolidate(memory_home=self.home, config=self.cfg, provider_override=ChainProvider(), sync_targets=False)
        # Both A and B must be deactivated; C survives; L1 ref repoints from A all the way to C!
        self.assertEqual(self.engine.get_record(rec_a.id).is_active, 0)
        self.assertEqual(self.engine.get_record(rec_b.id).is_active, 0)
        self.assertEqual(self.engine.get_record(rec_c.id).is_active, 1)
        out_l1 = self.engine.read_l1_handbook()
        self.assertNotIn(rec_a.id, out_l1)
        self.assertNotIn(rec_b.id, out_l1)
        self.assertIn(rec_c.source_file, out_l1)

    def test_omitted_group_applicability_inheritance_and_consolidated_bare_slug_preservation(self) -> None:
        ws_a = "/Users/demo/code/alpha-bare"
        ws_b = "/Users/demo/code/beta-bare"
        ws_codex = "/Users/demo/code/codex-suite"

        old_a = self.engine.upsert_record(
            MemoryRecord(
                id="old-alpha-bare",
                slug="shared-bare-slug",
                source_agent="agy",
                category="note",
                title="Alpha 旧记录",
                workspace=ws_a,
                summary="旧",
                updated_at=100,
            ),
            write_markdown=False,
            mark_consolidated=True,
        )
        # Already consolidated, non-dirty active record in project B sharing `shared-bare-slug`
        live_b = self.engine.upsert_record(
            MemoryRecord(
                id="live-beta-bare",
                slug="shared-bare-slug",
                source_agent="codex",
                category="rollout",
                title="Beta 已归并有效记录",
                workspace=ws_b,
                summary="一直有效",
                updated_at=100,
            ),
            write_markdown=False,
            mark_consolidated=True,
        )
        new_a = self.engine.upsert_record(
            MemoryRecord(
                id="new-alpha-bare",
                slug="alpha-new-slug",
                source_agent="agy",
                category="note",
                title="Alpha 新记录",
                workspace=ws_a,
                summary="新",
                raw_memory=json.dumps({"superseded_slugs": ["shared-bare-slug"]}),
                updated_at=200,
            ),
            mark_consolidated=False,
        )
        agy_dirty_for_codex_ws = self.engine.upsert_record(
            MemoryRecord(
                id="agy-dirty-wrong-group",
                slug="agy-note-in-codex-ws",
                source_agent="agy",
                category="note",
                title="AGY 专属笔记",
                workspace=ws_codex,
                applicability="agy_only",
                summary="不应挂入省略了标签但原本是 codex_only 的章节",
                updated_at=200,
            ),
            mark_consolidated=False,
        )

        old_l1 = (
            f"# Task Group: Alpha Bare\n[workspace: {ws_a}]\n\n正文。\n\n## 关联 L2 档案\n- SQLite 复盘：`shared-bare-slug`\n\n"
            f"# Task Group: Beta Bare\n[workspace: {ws_b}]\n\n正文。\n\n## 关联 L2 档案\n- SQLite 复盘：`shared-bare-slug`\n\n"
            f"# Task Group: Codex Suite\n[workspace: {ws_codex}]\n[applicability: codex_only]\n\n正文。\n"
        )
        self.engine.apply_consolidation_patch(ConsolidationPatch(
            updated_l0_summary="## User preferences\n\n## General Tips\n",
            updated_l1_handbook=old_l1,
        ))

        class OmittingProvider:
            def generate_structured(self, **_kwargs):
                # LLM rewrites Codex Suite WITHOUT the `[applicability: codex_only]` tag!
                return {
                    "updated_l0_summary": "## User preferences\n\n## General Tips\n",
                    "updated_l1_handbook": (
                        f"# Task Group: Alpha Bare\n[workspace: {ws_a}]\n\n正文。\n\n"
                        f"# Task Group: Beta Bare\n[workspace: {ws_b}]\n\n正文。\n\n"
                        f"# Task Group: Codex Suite\n[workspace: {ws_codex}]\n\n重写后漏了 applicability 标签。\n"
                    ),
                    "tips_list": [],
                    "preferences_list": [],
                    "changelog": "test omit",
                }

        run_consolidate(memory_home=self.home, config=self.cfg, provider_override=OmittingProvider(), sync_targets=False)
        self.assertEqual(self.engine.get_record(old_a.id).is_active, 0)
        self.assertEqual(self.engine.get_record(live_b.id).is_active, 1)

        out_l1 = self.engine.read_l1_handbook()
        part_alpha, rest = out_l1.split("# Task Group: Beta Bare", 1)
        part_beta, part_codex = rest.split("# Task Group: Codex Suite", 1)

        # Alpha's bare slug repointed to new_a; Beta's bare slug `shared-bare-slug` MUST remain intact!
        self.assertIn(new_a.source_file, part_alpha)
        self.assertNotIn("`shared-bare-slug`", part_alpha)
        self.assertIn("`shared-bare-slug`", part_beta)
        # Codex Suite inherited `codex_only` from old_l1, so `agy_only` record was NOT attached!
        self.assertNotIn(agy_dirty_for_codex_ws.source_file, part_codex)
        # And `[applicability: codex_only]` was persisted into the published L1 document so a SECOND round stays protected!
        self.assertIn("[applicability: codex_only]", part_codex)

        agy_round2 = self.engine.upsert_record(
            MemoryRecord(
                id="agy-dirty-round-2",
                slug="agy-note-round-2",
                source_agent="agy",
                category="note",
                title="第二轮 AGY 笔记",
                workspace=ws_codex,
                applicability="agy_only",
                summary="第二轮归并仍须保持隔离",
                updated_at=300,
            ),
            mark_consolidated=False,
        )
        run_consolidate(memory_home=self.home, config=self.cfg, provider_override=OmittingProvider(), sync_targets=False)
        out_round2 = self.engine.read_l1_handbook().split("# Task Group: Codex Suite", 1)[1]
        self.assertIn("[applicability: codex_only]", out_round2)
        self.assertNotIn(agy_round2.source_file, out_round2)

    def test_shared_parent_l0_hint_bare_slug_does_not_repoint_sibling_group(self) -> None:
        l0 = (
            "## User preferences\n\n## General Tips\n\n## What's in Memory\n"
            "### 共享项目根 (`/Users/demo/projects`)\n"
            "- L1 `MEMORY.md` → `# Task Group: Alpha 服务`、`# Task Group: Beta 服务`\n"
        )
        old_alpha = self.engine.upsert_record(
            MemoryRecord(
                id="old-alpha-shared-parent",
                slug="dup-bare",
                source_agent="agy",
                category="note",
                title="Alpha 旧记录",
                workspace="/Users/demo/projects/alpha",
                summary="Alpha 旧",
                updated_at=100,
            ),
            write_markdown=False,
            mark_consolidated=True,
        )
        live_beta = self.engine.upsert_record(
            MemoryRecord(
                id="live-beta-shared-parent",
                slug="dup-bare",
                source_agent="codex",
                category="rollout",
                title="Beta 活跃记录",
                workspace="/Users/demo/projects/beta",
                summary="Beta 仍有效",
                updated_at=100,
            ),
            write_markdown=False,
            mark_consolidated=True,
        )
        new_alpha = self.engine.upsert_record(
            MemoryRecord(
                id="new-alpha-shared-parent",
                slug="alpha-fresh",
                source_agent="agy",
                category="note",
                title="Alpha 新记录",
                workspace="/Users/demo/projects/alpha",
                summary="Alpha 新",
                raw_memory=json.dumps({"superseded_slugs": ["dup-bare"]}),
                updated_at=200,
            ),
            mark_consolidated=False,
        )
        l1 = (
            "# Task Group: Alpha 服务\n\n正文。\n\n## 关联 L2 档案\n- SQLite 复盘：`dup-bare`\n\n"
            "# Task Group: Beta 服务\n\n正文。\n\n## 关联 L2 档案\n- SQLite 复盘：`dup-bare`\n"
        )
        self.engine.apply_consolidation_patch(ConsolidationPatch(updated_l0_summary=l0, updated_l1_handbook=l1))

        class SharedParentProvider:
            def generate_structured(self, **_kwargs):
                return {
                    "updated_l0_summary": l0,
                    "updated_l1_handbook": "# Task Group: Alpha 服务\n\n正文。\n\n# Task Group: Beta 服务\n\n正文。\n",
                    "tips_list": [],
                    "preferences_list": [],
                    "changelog": "alpha only",
                }

        run_consolidate(memory_home=self.home, config=self.cfg, provider_override=SharedParentProvider(), sync_targets=False)
        self.assertEqual(self.engine.get_record(old_alpha.id).is_active, 0)
        self.assertEqual(self.engine.get_record(live_beta.id).is_active, 1)
        alpha_sec, beta_sec = self.engine.read_l1_handbook().split("# Task Group: Beta 服务", 1)
        self.assertIn(new_alpha.source_file, alpha_sec)
        self.assertNotIn("`dup-bare`", alpha_sec)
        # Beta's bare `dup-bare` MUST NOT be repointed to Alpha's new file!
        self.assertIn("`dup-bare`", beta_sec)
        self.assertNotIn(new_alpha.source_file, beta_sec)


    def test_backfill_skips_non_session_categories_and_does_not_read_state(self) -> None:
        for category in ("task_group", "runbook", "tip", "preference"):
            self.engine.upsert_record(MemoryRecord(id=category, slug=category, category=category, source_agent="manual",
                                                   title=category, summary="no transcript"), write_markdown=False)
        with patch.object(StateManager, "list_sessions") as sessions:
            StorageEngine(self.home)
        sessions.assert_not_called()

    def test_backfill_uses_literal_prefixes_and_exact_id_priority(self) -> None:
        rows = ["agy:a_b@part", "agy:aXb@part", "agy:a%b\\c@part", "raw-id", "record-id", "agy:key"]
        for rid in rows:
            self.engine.upsert_record(MemoryRecord(id=rid, slug=rid, category="rollout", title=rid, source_agent="agy",
                                                   source_file="rollouts/shared.md", summary="unchanged"), write_markdown=False)
        sessions = [
            {"session_key": "agy:a_b", "source_path": "/tmp/underscore.jsonl"},
            {"session_key": "agy:a%b\\c", "source_path": "/tmp/percent.jsonl"},
            {"session_key": "codex:raw-id", "source_path": "/tmp/raw.jsonl"},
            {"session_key": "agy:key", "record_id": "record-id", "source_path": "/tmp/exact.jsonl"},
            {"source_file": "shared.md", "source_path": "/tmp/file.jsonl"},
        ]
        with patch.object(StateManager, "list_sessions", return_value=sessions):
            reopened = StorageEngine(self.home)
        expected = ["underscore", "file", "percent", "raw", "exact", "exact"]
        for rid, name in zip(rows, expected):
            self.assertEqual(reopened.get_record(rid).transcript_path, f"/tmp/{name}.jsonl")

    def test_backfill_rejects_ignored_ambiguous_ids_prefixes_and_bare_files(self) -> None:
        for rid, source in [("private", "notes/private.md"), ("dupe", "notes/unique.md"),
                            ("agy:prefix@part", None), ("ambiguous-file", "notes/shared.md"),
                            ("same-path", "rollouts/same.md"), ("legacy", "./notes/legacy.md")]:
            self.engine.upsert_record(MemoryRecord(id=rid, slug=rid, category="note", title=rid, source_agent="agy",
                                                   source_file=source, summary="unchanged"), write_markdown=False)
        sessions = [
            {"record_id": "private", "source_path": "/tmp/private", "source_file": "private.md", "ignored": True},
            {"session_key": "agy:dupe", "source_path": "/tmp/a"},
            {"session_key": "codex:dupe", "source_path": "/tmp/b"},
            {"source_path": "/tmp/unique", "source_file": "unique.md"},
            {"session_key": "agy:prefix", "source_path": "/tmp/a"},
            {"session_key": "agy:prefix", "source_path": "/tmp/b"},
            {"source_path": "/tmp/a", "source_file": "shared.md"},
            {"source_path": "/tmp/b", "source_file": "shared.md"},
            {"source_path": "/tmp/same", "source_file": "same.md"},
            {"source_path": "/tmp/same", "source_file": "rollouts/same.md"},
            {"transcriptPath": "/tmp/legacy", "lastNoteFile": "legacy.md"},
            {"record_id": "legacy"},
        ]
        with patch.object(StateManager, "list_sessions", return_value=sessions):
            reopened = StorageEngine(self.home)
        for rid in ("private", "dupe", "agy:prefix@part", "ambiguous-file"):
            self.assertEqual(reopened.get_record(rid).transcript_path, "")
        self.assertEqual(reopened.get_record("same-path").transcript_path, "/tmp/same")
        self.assertEqual(reopened.get_record("legacy").transcript_path, "/tmp/legacy")

    def test_backfill_second_initialization_has_zero_sql_updates_even_with_unmatched_notes(self) -> None:
        for rid in ("agy:backfill", "remember-manual"):
            self.engine.upsert_record(MemoryRecord(id=rid, slug=rid, category="note", title=rid, source_agent="agy",
                                                   summary="unchanged"), write_markdown=False)
        StateManager(self.home).mark_extracted("agy:backfill", mtime=1, source_agent="agy", source_path="/tmp/session")
        trace = []
        connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_trace_callback(trace.append)
            return conn

        with patch("trimemory.storage.engine.sqlite3.connect", side_effect=traced_connect):
            StorageEngine(self.home)
            self.assertTrue(any(sql.upper().startswith("UPDATE MEMORIES") for sql in trace))
            trace.clear()
            StorageEngine(self.home)
            self.assertFalse(any(sql.upper().startswith("UPDATE MEMORIES") for sql in trace), trace)

    def test_append_refs_merges_buckets_preserves_order_and_deduplicates(self) -> None:
        handbook = (
            "# Other\nuntouched\n\n# Task Group: Demo\nNarrative\n\n## 关联 L2 档案\n"
            "- 核心 L2 手册：`runbooks/old/SKILL.md`\n"
            "- 磁盘复盘：`rollouts/old.md`\n"
            "- SQLite 复盘（用 `trimemory show \"<id-or-slug>\"` 读取）：`old` (`old-id`)\n\n"
            "## Next\nKeep this.\n"
        )
        additions = {"Demo": [L2RefItem("notes/new.md"), L2RefItem("runbooks/new/SKILL.md"),
                               L2RefItem("new", "new-id"), L2RefItem("rollouts/old.md"),
                               L2RefItem("notes/new.md"), L2RefItem("old", "old-id")]}
        updated = append_items_to_group_refs(handbook, additions)
        expected = handbook.replace("`runbooks/old/SKILL.md`", "`runbooks/old/SKILL.md`、`runbooks/new/SKILL.md`")
        expected = expected.replace("- 磁盘复盘：`rollouts/old.md`", "- 笔记与磁盘复盘：`rollouts/old.md`、`notes/new.md`")
        expected = expected.replace("`old` (`old-id`)", "`old` (`old-id`)、`new` (`new-id`)")
        self.assertEqual(updated, expected)
        self.assertEqual(append_items_to_group_refs(updated, additions), updated)

    def test_append_refs_reuses_all_existing_label_variants(self) -> None:
        for label, item in [("核心手册", "runbooks/new/SKILL.md"), ("运维手册", "runbooks/new/SKILL.md"),
                            ("笔记与磁盘复盘", "notes/new.md"), ("关联文件", "rollouts/new.md"),
                            ("SQLite 复盘", "new-db-id")]:
            with self.subTest(label=label):
                seed = f"# Task Group: Demo\n## 关联 L2 档案\n- {label}：`old`\n"
                updated = append_items_to_group_refs(seed, {"Demo": [L2RefItem(item)]})
                self.assertEqual(updated, seed.replace("`old`", f"`old`、`{item}`"))

    def test_append_refs_creates_only_missing_standard_lines(self) -> None:
        seed = "# Task Group: Demo\nNarrative\n\n# Footer\nKeep\n"
        items = [L2RefItem("runbooks/new/SKILL.md"), L2RefItem("rollouts/new.md"), L2RefItem("slug", "id")]
        updated = append_items_to_group_refs(seed, {"Demo": items})
        self.assertIn("- 核心手册：`runbooks/new/SKILL.md`\n- 磁盘复盘：`rollouts/new.md`", updated)
        self.assertIn('- SQLite 复盘（用 `trimemory show "<id-or-slug>"` 读取）：`slug` (`id`)', updated)
        self.assertTrue(updated.endswith("# Footer\nKeep\n"))
        self.assertNotIn("- 关联文件：", updated)

    def _topic_fixture(self):
        groups = [
            ("NovaProxy 架构、上游同步、模型目录与代理诊断", "/demo/novaproxy-2.7.40", "novaproxy-gateway"),
            ("EdgeRelay 自管服务、原子升级与配额优先级自动化", "/demo/自动化任务", "edgerelay-quota"),
            ("CloudEdge 节点运维、TLS 安全加固、内核修复与线路诊断", "/demo/edge-node", "cloudedge-tls-routing-latency"),
            ("Codex 客户端角色配置、自动化任务、Sandbox 与工具环境约定", "/demo/client", "codex-sandbox"),
        ]
        handbook = ""
        for title, ws, stem in groups:
            ref = f"rollouts/{stem}.md"
            (self.home / ref).write_text("# Seed\n", encoding="utf-8")
            handbook += f"# Task Group: {title}\n[workspace: {ws}]\n## 关联 L2 档案\n- 磁盘复盘：`{ref}`\n\n"
        samples = [
            ("codex-subagents-model-reasoning-settings", "/demo/edge-node", "2026-10-30T15-26-49-cUR1-codex_subagents_model_reasoning_settings"),
            ("codex-remote-model-availability", "/demo/novaproxy-2.7.40", "2026-11-01T17-09-54-stPR-codex_remote_model_availability"),
            ("novaproxy-toolsearch-audit-v2-10-1-merge-search-loop", "/demo/novaproxy-2.7.40", "2026-08-05T14-01-44-pYdk-novaproxy_toolsearch_audit_v2_10_1_merge_search_loop"),
            ("edgerelay-daily-version-check-7-3-17-upgrade", "/demo/自动化任务", "2026-09-25T14-01-52-8zgR-edgerelay_daily_version_check_7_3_17_upgrade"),
            ("edgerelay-upgrade-7-3-8-to-7-3-9", "/demo/自动化任务", "2026-09-20T14-01-15-bdfY-edgerelay_upgrade_7_3_8_to_7_3_9"),
        ]
        records = [self.engine.upsert_record(MemoryRecord(
            id=f"sample-{i}", slug=slug, title=slug, category="rollout", workspace=ws, source_agent="codex",
            source_file=f"rollouts/{stem}.md", summary="test fixture"), mark_consolidated=True)
            for i, (slug, ws, stem) in enumerate(samples)]
        return handbook, groups, records

    def test_topic_routing_keeps_ascii_boundaries_and_five_real_regressions(self) -> None:
        handbook, definitions, records = self._topic_fixture()
        groups = parse_l1_groups(handbook)
        expected = [None, None, definitions[0][0], definitions[1][0], definitions[1][0]]
        self.assertEqual([match_task_group_for_auto_attach(r, groups) for r in records], expected)

    def test_topic_routing_rejects_candidate_when_another_group_has_more_matches(self) -> None:
        handbook, _, _ = self._topic_fixture()
        rec = MemoryRecord(id="competing", slug="novaproxy-codex-sandbox", source_agent="codex", category="rollout",
                           title="", workspace="/demo/novaproxy-2.7.40")
        self.assertIsNone(match_task_group_for_auto_attach(rec, parse_l1_groups(handbook)))

    def test_topic_routing_accepts_tags_and_chinese_phrases_but_not_generic_words(self) -> None:
        groups = parse_l1_groups("# Task Group: 欧区 Store\n[workspace: /demo/自动化任务]\n")
        rec = MemoryRecord(id="tagged", slug="daily-version-check", source_agent="codex", category="rollout",
                           title="欧区", workspace="/demo/自动化任务")
        self.assertEqual(match_task_group_for_auto_attach(rec, groups), "欧区 Store")
        rec.title = "欧区账户购买"
        self.assertEqual(match_task_group_for_auto_attach(rec, groups), "欧区 Store")
        rec.title, rec.tags = "", ["store"]
        self.assertEqual(match_task_group_for_auto_attach(rec, groups), "欧区 Store")
        rec.tags = []
        self.assertIsNone(match_task_group_for_auto_attach(rec, groups))

    def test_topic_routing_uses_filename_without_timestamp_or_short_hash(self) -> None:
        groups = parse_l1_groups("# Task Group: NovaProxy\n[workspace: /demo/repo]\n\n"
                                 "# Task Group: pYdk unrelated\n[workspace: /demo/other]\n")
        rec = MemoryRecord(id="filename", source_agent="codex", category="rollout", slug="daily-check",
                           title="update", workspace="/demo/repo",
                           source_file="rollouts/2026-08-05T14-01-44-pYdk-novaproxy_audit.md")
        self.assertEqual(match_task_group_for_auto_attach(rec, groups), "NovaProxy")
        rec.workspace, rec.source_file = "/demo/other", "rollouts/2026-08-05T14-01-44-pYdk-daily_check.md"
        self.assertIsNone(match_task_group_for_auto_attach(rec, groups))

    def test_topic_routing_ignores_inactive_competitors_and_generic_cwd(self) -> None:
        groups = parse_l1_groups("# Task Group: MetricsBar\n[workspace: /demo/metricsbar]\n\n"
                                 "# Task Group: MetricsBar GPU\n[workspace: /demo/retired]\n")
        groups[1].is_active = False
        rec = MemoryRecord(id="metricsbar", source_agent="codex", category="rollout", slug="metricsbar-gpu-fix",
                           title="", workspace="/demo/metricsbar")
        self.assertEqual(match_task_group_for_auto_attach(rec, groups), "MetricsBar")
        groups = parse_l1_groups("# Task Group: Example\n[workspace: /demo/自动化任务]\n")
        rec.workspace, rec.slug, rec.title = "/demo/自动化任务", "daily-check", "自动化任务设置更新"
        self.assertIsNone(match_task_group_for_auto_attach(rec, groups))

    def test_topic_mismatch_audit_stays_healthy_and_fix_only_attaches_valid_records(self) -> None:
        handbook, definitions, records = self._topic_fixture()
        self.engine.apply_consolidation_patch(ConsolidationPatch(updated_l0_summary="", updated_l1_handbook=handbook))
        audit = self.engine.audit_hierarchy()
        self.assertEqual(audit["attachable_orphan_count"], 3)
        by_id = {row["id"]: row for row in audit["orphan_records"]}
        for rec, hint in zip(records[:2], [definitions[2][0], definitions[0][0]]):
            self.assertIsNone(by_id[rec.id]["suggested_group"])
            self.assertEqual(by_id[rec.id]["workspace_group_hint"], hint)
            self.assertEqual(by_id[rec.id]["skip_reason"], "topic_mismatch")
        repair = self.engine.repair_hierarchy_links()
        self.assertEqual({r["id"] for r in repair["attached_orphans"]}, {r.id for r in records[2:]})
        healthy = self.engine.audit_hierarchy()
        self.assertTrue(healthy["healthy"])
        self.assertEqual(healthy["attachable_orphan_count"], 0)
        self.assertEqual(len(healthy["orphan_records"]), 2)
        self.assertFalse(self.engine.repair_hierarchy_links()["changed"])

    def test_stage2_automatic_attachment_uses_topic_gate(self) -> None:
        from trimemory.strategies.three_tier import _attach_unlinked_dirty_records
        handbook, definitions, records = self._topic_fixture()
        updated = _attach_unlinked_dirty_records(handbook, "", records)
        for rec in records[:2]:
            self.assertNotIn(rec.source_file, updated)
        groups = {g.title: g for g in parse_l1_groups(updated)}
        self.assertIn(records[2].source_file, groups[definitions[0][0]].ref_body)
        for rec in records[3:]:
            self.assertIn(rec.source_file, groups[definitions[1][0]].ref_body)

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser-free editor execution")
    def test_search_editor_loads_out_of_slice_metadata_and_escapes_html(self) -> None:
        from trimemory.ui.server import STATIC_DIR
        i18n_js_path = STATIC_DIR / "i18n.js"
        app_js_path = STATIC_DIR / "app.js"
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const i18nJsCode = fs.readFileSync(process.argv[1], 'utf8');
const appJsCode = fs.readFileSync(process.argv[2], 'utf8');
const elements = new Map();
const makeEl = id => ({
  id, value: '', innerHTML: '', textContent: '', hidden: false, disabled: false,
  style: {}, classList: { toggle() {} }, addEventListener() {}, querySelectorAll: () => [],
});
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
const calls = [];
const target = {
  id: 'outside/100', title: 'Outside slice', category: 'rollout', source_agent: 'codex',
  summary: 'Summary', tags: [], is_active: 1, recall_count: 7, transcript_path: '/tmp/a<&>.jsonl',
};
const store = {};
const ctx = {
  __TRIMEMORY_TEST_NO_BOOT__: true,
  document: docStub,
  localStorage: { getItem: k => store[k] || null, setItem: (k, v) => { store[k] = String(v); } },
  window: { location: { hash: '' }, history: { replaceState() {} }, addEventListener() {} },
  fetch: async (url) => {
    const p = String(url).replace(/^\/api\//, '');
    calls.push(p);
    const body = p.startsWith('memories?')
      ? { memories: [{ id: 'other', category: 'note', title: 'other', is_active: 1 }] }
      : { record: target };
    return { ok: true, json: async () => body };
  },
  setTimeout, clearTimeout, Promise, URLSearchParams, console, assert, calls, target, elements,
};
ctx.window.TriMemoryI18n = undefined;
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(i18nJsCode, ctx, { filename: 'i18n.js' });
vm.runInContext(appJsCode + `\n;globalThis.__testRun = async () => {
  activeGroupTitles = ['Demo Group'];
  await selectRecord(target.id);
  assert.equal(calls[0], 'memories/outside%2F100');
  assert.equal(current.id, target.id);
  assert.equal(records.some(x => x.id === target.id), false);
  assert.equal($('record-metadata').hidden, false);
  assert.match($('record-metadata').innerHTML, /🔥 7 recall\\(s\\)/);
  assert.match($('record-metadata').innerHTML, /Transcript: <code>\\/tmp\\/a&lt;&amp;&gt;.jsonl<\\/code>/);
  assert.match($('record-metadata').innerHTML, /outside\\/100/);
  assert.match(renderSearchItemCard(target), /🔥 7/);
  assert.doesNotMatch(renderSearchItemCard({ ...target, recall_count: 0 }), /🔥/);
  // Verify live Chinese switch
  setUiLang('zh');
  fill();
  assert.match($('record-metadata').innerHTML, /🔥 已召回 7 次/);
  assert.match($('record-metadata').innerHTML, /原始会话日志：<code>\\/tmp\\/a&lt;&amp;&gt;.jsonl<\\/code>/);
  current = null;
  fill();
  assert.equal($('record-metadata').hidden, true);
  assert.equal($('record-metadata').innerHTML, '');
};`, ctx, { filename: 'app.js' });
ctx.__testRun().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run([shutil.which("node"), "-e", script, str(i18n_js_path), str(app_js_path)], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_ui_detail_api_returns_metadata_for_record_beyond_first_100(self) -> None:
        import threading
        for i in range(101):
            self.engine.upsert_record(MemoryRecord(id=f"slice-{i}", slug=f"slice-{i}", category="rollout", source_agent="codex",
                title=f"record-{i}", summary="fixture", updated_at=100 + i,
                recall_count=9 if i == 0 else 0, transcript_path="/tmp/old-log" if i == 0 else ""), write_markdown=False)
        server = create_ui_server(memory_home=self.home, port=0, config=self.cfg)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}/api/memories"
        with urllib.request.urlopen(base, timeout=3) as response:
            rows = json.load(response)["memories"]
        self.assertEqual(len(rows), 100)
        self.assertNotIn("slice-0", [r["id"] for r in rows])
        with urllib.request.urlopen(base + "/slice-0", timeout=3) as response:
            record = json.load(response)["record"]
        self.assertEqual(record["recall_count"], 9)
        self.assertEqual(record["transcript_path"], "/tmp/old-log")


class OutputLinkAuditTests(IsolatedMemoryTestCase):
    TEMP_PREFIX = "trimemory-hook-test-"

    def setUp(self) -> None:
        super().setUp()
        self.transcript = self.root / "transcript.jsonl"
        self.target = self.root / "source with 中文.py"
        self.target.write_text("def expected_symbol():\n    pass\n" + "# filler\n" * 28, encoding="utf-8")
        self.step = 0

    def invoke(self, content, **overrides):
        self.step += 1
        self.transcript.write_text(json.dumps({"type": "PLANNER_RESPONSE", "step_index": self.step,
                                               "content": content}) + "\n", encoding="utf-8")
        payload = {"conversationId": "sandbox", "transcriptPath": str(self.transcript), "executionNum": 1,
                   "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, **overrides}
        return self.verify(payload)

    def verify(self, payload):
        with patch("trimemory.output_link_audit.tempfile.gettempdir", return_value=str(self.root)):
            return output_link_audit.verify_output(payload)

    def test_valid_encoded_links_and_nearby_symbol_are_allowed(self) -> None:
        self.assertEqual(self.invoke(f"[source.py]({self.target.as_uri()}#L1-L2) [`expected_symbol`]({self.target.as_uri()}#L6)"), {})

    def test_missing_file_is_rejected_with_specific_link(self) -> None:
        url = (self.root / "missing.py").as_uri()
        result = self.invoke(f"[missing]({url})")
        self.assertEqual(result["decision"], "continue")
        self.assertIn(url, result["reason"])
        self.assertTrue(result["reason"].startswith("Final response link check failed:"))

    def test_out_of_bounds_and_reversed_ranges_are_rejected(self) -> None:
        for anchor in ("L0", "L31", "L2-L1", "L1-L31"):
            with self.subTest(anchor=anchor):
                self.assertEqual(self.invoke(f"[source.py]({self.target.as_uri()}#{anchor})")["decision"], "continue")

    def test_symbol_offset_and_identifier_boundaries_are_rejected(self) -> None:
        for symbol, anchor in [("expected_symbol", "L20"), ("expected", "L1")]:
            with self.subTest(symbol=symbol):
                result = self.invoke(f"[`{symbol}`]({self.target.as_uri()}#{anchor})")
                self.assertEqual(result["decision"], "continue")
                self.assertIn("symbol " + symbol, result["reason"])

    def test_filenames_and_fenced_code_are_not_symbol_checked(self) -> None:
        missing = (self.root / "missing").as_uri()
        content = f"```markdown\n[bad]({missing})\n```\n[`source.py`]({self.target.as_uri()}#L20)"
        self.assertEqual(self.invoke(content), {})

    def test_truncated_content_uses_matching_full_step_and_latest_planner(self) -> None:
        missing = (self.root / "missing").as_uri()
        rows = [{"type": "PLANNER_RESPONSE", "step_index": 7, "content": "short", "truncated_fields": ["content"]},
                {"type": "TOOL_RESPONSE", "step_index": 8, "content": "ignore"}]
        self.transcript.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        full_rows = [{"type": "PLANNER_RESPONSE", "step_index": 6, "content": "old"},
                     {"type": "PLANNER_RESPONSE", "step_index": 7, "content": f"[bad]({missing})"},
                     {"type": "PLANNER_RESPONSE", "step_index": 9, "content": "unrelated"}]
        self.transcript.with_name("transcript_full.jsonl").write_text("\n".join(json.dumps(r) for r in full_rows), encoding="utf-8")
        result = self.verify({"conversationId": "full", "transcriptPath": str(self.transcript),
                              "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
        self.assertEqual(result["decision"], "continue")
        self.assertIn(missing, result["reason"])

    def test_execution_limit_and_repeated_step_are_fail_open(self) -> None:
        missing = (self.root / "missing").as_uri()
        self.assertEqual(self.invoke(f"[bad]({missing})", executionNum=3), {})
        result = self.invoke(f"[bad]({missing})")
        self.assertEqual(result["decision"], "continue")
        payload = {"conversationId": "sandbox", "transcriptPath": str(self.transcript), "executionNum": 1,
                   "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}
        self.assertEqual(self.verify(payload), {})

    def test_canceled_busy_malformed_and_expired_budget_are_fail_open(self) -> None:
        bad = f"[bad]({(self.root / 'missing').as_uri()})"
        for override in ({"terminationReason": "USER_CANCELED"}, {"fullyIdle": False}, {"fullyIdle": 1},
                         {"executionNum": "bad"}, {"transcriptPath": str(self.root / "missing.jsonl")}):
            self.assertEqual(self.invoke(bad, **override), {})
        self.assertEqual(output_link_audit.verify_output(None), {})
        self.assertEqual(output_link_audit.verify_output({"terminationReason": "NO_TOOL_CALL", "fullyIdle": True,
            "transcriptPath": str(self.transcript)}, deadline=0), {})

    def test_standalone_script_emits_json_and_exits_zero_on_invalid_stdin(self) -> None:
        script = self.root / "verify_final_output.py"
        script.write_bytes(Path(output_link_audit.__file__).read_bytes())
        for stdin in ("not json", "null", '{"terminationReason":"ERROR"}'):
            result = subprocess.run([sys.executable, str(script)], input=stdin, capture_output=True,
                text=True, timeout=2, env=dict(os.environ, TMPDIR=str(self.root)))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {})


if __name__ == "__main__":
    unittest.main()

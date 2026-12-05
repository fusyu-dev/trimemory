from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from trimemory.migration import migrate_from_codex
from trimemory.models import ConsolidationPatch, MemoryRecord
from trimemory.storage import StateManager, StorageEngine
from trimemory.storage.state import rotate_log_file


class SwarmStorageSearchGovernanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="trimemory-swarm-storage-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "mem_home"
        self.agy_brain = self.root / "agy_brain"
        self.codex_home = self.root / "codex_home"
        self.agy_brain.mkdir(parents=True, exist_ok=True)
        self.codex_home.mkdir(parents=True, exist_ok=True)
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
        self.engine = StorageEngine(self.home)
        self.engine.ensure_seed_files()
        self.state = StateManager(self.home)

    def _rec(self, rid: str, **kwargs: object) -> MemoryRecord:
        defaults: dict[str, object] = {
            "id": rid,
            "source_agent": "codex",
            "slug": rid,
            "category": "rollout",
            "title": f"Title {rid}",
            "workspace": "",
            "summary": f"Summary for {rid}",
            "created_at": 1700000000,
            "updated_at": 1700000000,
            "valid_from": 1700000000,
            "applicability": "universal",
        }
        defaults.update(kwargs)
        return MemoryRecord(**defaults)  # type: ignore[arg-type]

    def test_readonly_engine_skips_storage_lock_and_falls_back_when_uninitialized(self) -> None:
        fresh_home = self.root / "fresh_ro_home"
        fallback_engine = StorageEngine(fresh_home, read_only=True)
        self.assertFalse(fallback_engine._read_only)
        self.assertTrue((fresh_home / "storage/memory.sqlite").is_file())

        self.engine.upsert_record(
            self._rec("ro-1", title="Readonly Fast Path", summary="lockless search verification"),
            write_markdown=False,
            mark_consolidated=True,
        )

        locked = threading.Event()
        release = threading.Event()

        def _hold_storage_lock() -> None:
            with self.state.lock("storage", timeout=5.0):
                locked.set()
                release.wait(5.0)

        holder = threading.Thread(target=_hold_storage_lock)
        holder.start()
        try:
            self.assertTrue(locked.wait(2.0))
            ro_engine = StorageEngine(self.home, read_only=True)
            self.assertTrue(ro_engine._read_only)
            hits = ro_engine.search("lockless search")
            self.assertEqual([h.id for h in hits], ["ro-1"])
            self.assertEqual(ro_engine.stats()["active_count"], 1)
            self.assertTrue(ro_engine.audit_hierarchy()["healthy"])
        finally:
            release.set()
            holder.join(3.0)

    def test_state_memory_snapshot_zero_io_error_persistence_last_runs_and_log_rotation(self) -> None:
        self.state.save({
            "conversations": {
                "conv-a": {
                    "source_agent": "agy",
                    "last_extracted_mtime": 1700000000,
                    "lastExtractedAt": 1700000000,
                },
                "codex:conv-fail": {
                    "source_agent": "codex",
                    "scan_failure_mtime": 500.0,
                    "scan_retry_after": 2000.0,
                },
            }
        })
        sessions_snapshot = self.state.load()["conversations"]
        with patch.object(StateManager, "load", side_effect=AssertionError("unexpected state.json disk read")):
            self.assertFalse(
                self.state.should_scan("agy:conv-a", 1700000000.5, idle_seconds=0, now=1700010000, sessions=sessions_snapshot)
            )
            self.assertTrue(
                self.state.should_scan("agy:conv-a", 1700000001.2, idle_seconds=0, now=1700010000, sessions=sessions_snapshot)
            )
            self.assertFalse(
                self.state.scan_retry_due("codex:conv-fail", 500.0, now=1500.0, sessions=sessions_snapshot)
            )
            self.assertTrue(
                self.state.scan_retry_due("codex:conv-fail", 500.0, now=2500.0, sessions=sessions_snapshot)
            )

        long_err = "Provider timeout: " + ("X" * 400)
        self.state.mark_scan_failed(
            "agy:err-sess",
            mtime=123.0,
            source_agent="agy",
            source_path="/tmp/tx.jsonl",
            retryable=True,
            error=long_err,
        )
        failed_entry = self.state.get_session_state("agy:err-sess")
        assert failed_entry is not None
        self.assertEqual(len(failed_entry["last_error"]), 300)
        self.assertGreater(failed_entry["last_failed_at"], 0)

        self.state.mark_extracted("agy:err-sess", mtime=124.0, source_agent="agy", source_path="/tmp/tx.jsonl")
        cleared_entry = self.state.get_session_state("agy:err-sess")
        assert cleared_entry is not None
        self.assertNotIn("last_error", cleared_entry)
        self.assertNotIn("last_failed_at", cleared_entry)

        for idx in range(12):
            self.state.record_run_summary("scan", {"seq": idx, "status": "ok"}, max_entries=10)
        self.state.record_run_summary("consolidate", {"processed": 3})
        runs = self.state.get_last_runs()
        self.assertEqual(len(runs["scan"]), 10)
        self.assertEqual(runs["scan"][0]["seq"], 11)
        self.assertTrue(runs["scan"][0]["timestamp"])
        self.assertEqual(len(runs["consolidate"]), 1)
        self.assertTrue(runs["consolidate"][0]["timestamp"])

        log_path = self.home / "sync/logs/scan.log"
        log_path.write_bytes(b"a" * 100)
        self.assertFalse(rotate_log_file(log_path, max_bytes=200))
        open_handle = log_path.open("a", encoding="utf-8")
        self.addCleanup(open_handle.close)
        inode_before = log_path.stat().st_ino
        log_path.write_bytes(b"L" * 512)
        self.assertTrue(rotate_log_file(log_path, max_bytes=256))
        self.assertEqual(log_path.stat().st_ino, inode_before)
        self.assertEqual(log_path.stat().st_size, 0)
        self.assertEqual((self.home / "sync/logs/scan.log.1").read_bytes(), b"L" * 512)

    def test_prune_stale_sessions_preserves_apfs_subsecond_guard_and_never_deletes_ignored(self) -> None:
        now = time.time()
        existing_tx = self.root / "live_transcript.jsonl"
        existing_tx.write_text("{}", encoding="utf-8")
        missing_old_tx = self.root / "missing_old.jsonl"
        missing_recent_tx = self.root / "missing_recent.jsonl"
        missing_ignored_tx = self.root / "missing_ignored.jsonl"

        self.state.save({
            "conversations": {
                "legacy-apfs": {
                    "conversationId": "legacy-apfs",
                    "source_agent": "agy",
                    "lastExtractedAt": 1700000000,
                    "last_extracted_mtime": 1700000000,
                    "timerPid": 4321,
                    "transcriptPath": str(existing_tx),
                    "lastUpdatedAt": 1700000005,
                    "lastResult": "written",
                    "lastNoteFile": "notes/legacy.md",
                    "workspacePaths": ["/repo/legacy"],
                    "recalled_files": [f"notes/f-{i}.md" for i in range(250)],
                },
                "stale-skipped": {
                    "source_agent": "codex",
                    "source_path": str(missing_old_tx),
                    "last_result": "skipped",
                    "skip_reason": "codex_subagent",
                    "last_extracted_mtime": now - 45 * 86400,
                    "ignored": False,
                },
                "recent-skipped": {
                    "source_agent": "codex",
                    "source_path": str(missing_recent_tx),
                    "last_result": "skipped",
                    "last_extracted_mtime": now - 5 * 86400,
                    "ignored": False,
                },
                "ignored-forever": {
                    "source_agent": "agy",
                    "source_path": str(missing_ignored_tx),
                    "last_result": "skipped",
                    "last_extracted_mtime": now - 120 * 86400,
                    "ignored": True,
                    "ignoredReason": "nomem_marker",
                    "ignoredAt": 1700000010,
                },
            }
        })

        dry = self.state.prune_stale_sessions(missing_max_age_days=30, dry_run=True)
        self.assertTrue(dry["changed"])
        self.assertEqual(dry["removed_stale_skipped"], ["stale-skipped"])
        self.assertIn("stale-skipped", self.state.load()["conversations"])

        applied = self.state.prune_stale_sessions(missing_max_age_days=30, dry_run=False)
        self.assertEqual(applied["removed_stale_skipped"], ["stale-skipped"])
        self.assertEqual(applied["cleaned_legacy_entries"], 2)
        self.assertEqual(applied["trimmed_recall_lists"], 1)

        convs = self.state.load()["conversations"]
        self.assertNotIn("stale-skipped", convs)
        self.assertIn("recent-skipped", convs)
        self.assertIn("ignored-forever", convs)
        self.assertFalse(self.state.can_commit_session("ignored-forever")[0])
        self.assertEqual(convs["ignored-forever"]["ignore_reason"], "nomem_marker")

        apfs = convs["legacy-apfs"]
        self.assertNotIn("lastExtractedAt", apfs)
        self.assertNotIn("timerPid", apfs)
        self.assertEqual(apfs["workspace"], "/repo/legacy")
        self.assertEqual(len(apfs["recalled_files"]), 200)
        self.assertEqual(apfs["recalled_files"][0], "notes/f-50.md")
        # Sub-second APFS mtime must still NOT trigger rescan after stripping lastExtractedAt!
        self.assertFalse(self.state.should_scan("agy:legacy-apfs", 1700000000.65, idle_seconds=7200, now=1700010000))
        self.assertTrue(self.state.should_scan("agy:legacy-apfs", 1700000001.05, idle_seconds=7200, now=1700010000))

    def test_backup_fts_slimming_auto_retention_and_restore_fts_rebuild(self) -> None:
        for i in range(15):
            prose = " ".join(f"unique_prose_term_{i}_{j} detailed diagnostic log" for j in range(120))
            self.engine.upsert_record(
                self._rec(f"bkp-{i}", title=f"Backup Doc {i}", summary=f"Summary {i}", raw_memory=prose),
                write_markdown=True,
                mark_consolidated=True,
            )
        live_size_before = self.engine.db_path.stat().st_size
        self.assertEqual(self.engine.stats()["fts_count"], 15)

        custom_dest = self.root / "external_custom_backup"
        manifest = self.engine.create_backup(custom_dest)
        self.assertTrue(manifest["fts_slimmed"])
        self.assertEqual(self.engine.stats()["fts_count"], 15)

        bkp_db = custom_dest / "storage/memory.sqlite"
        self.assertLess(bkp_db.stat().st_size, int(live_size_before * 0.5))
        with contextlib.closing(sqlite3.connect(str(bkp_db))) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM memories_fts").fetchone()[0], 0)
            self.assertLessEqual(conn.execute("SELECT count(*) FROM memories_fts_data").fetchone()[0], 3)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

        manual_keep_dir = self.home / "backups/user-pinned-folder"
        manual_keep_dir.mkdir(parents=True, exist_ok=True)
        for idx in range(5):
            self.engine.create_backup(label="scheduled", keep_auto=3)
            time.sleep(0.01)

        auto_dirs = [
            p.name for p in (self.home / "backups").iterdir()
            if p.is_dir() and p.name != "user-pinned-folder"
        ]
        self.assertEqual(len(auto_dirs), 3)
        self.assertTrue(manual_keep_dir.is_dir())
        self.assertTrue(custom_dest.is_dir())

        self.engine.delete_record("bkp-0")
        self.assertIsNone(self.engine.get_record("bkp-0"))
        restored = self.engine.restore_backup(custom_dest, keep_auto=3)
        self.assertEqual(restored["stats"]["fts_count"], 15)
        hits = self.engine.search("unique_prose_term_0_10")
        self.assertEqual([h.id for h in hits], ["bkp-0"])

    def test_format_record_view_dedupes_raw_json_and_slices_outline_section_lines_around(self) -> None:
        summary_md = "\n".join([
            "导语说明。",
            "",
            "## 架构概览",
            "第一层路由说明。",
            "```python",
            "# 代码块内的井号注释绝不能被解析为标题",
            "x = 1",
            "```",
            "",
            "## 故障根因",
            "定位到关键锚点 `proc_pid_rusage` 物理内存字段缺失。",
            "补充排查结论。",
            "",
            "### 子小节细节",
            "子小节末行。",
        ])
        raw_json = json.dumps({
            "rollout_summary": summary_md,
            "extracted_tips": ["Always check proc_pid_rusage."],
            "superseded_slugs": ["old-status-bug"],
        }, ensure_ascii=False)
        rec = self.engine.upsert_record(
            self._rec("view-1", category="note", title="Status 内存排查", summary=summary_md, raw_memory=raw_json),
            write_markdown=False,
            mark_consolidated=True,
        )

        default_view = self.engine.format_record_view(rec)
        self.assertTrue(default_view.get("raw_memory_deduped"))
        deduped_payload = json.loads(default_view["raw_memory"])
        self.assertNotIn("rollout_summary", deduped_payload)
        self.assertEqual(deduped_payload["extracted_tips"], ["Always check proc_pid_rusage."])
        self.assertEqual(deduped_payload["superseded_slugs"], ["old-status-bug"])
        # Original record in memory and DB remains untouched
        self.assertIn("rollout_summary", json.loads(rec.raw_memory))

        raw_view = self.engine.format_record_view(rec, raw=True)
        self.assertIn("rollout_summary", json.loads(raw_view["raw_memory"]))

        outline_view = self.engine.format_record_view(rec, outline=True)
        self.assertEqual(outline_view["view_mode"], "outline")
        self.assertEqual(outline_view["summary"], "")
        self.assertEqual([h["title"] for h in outline_view["headings"]], ["架构概览", "故障根因", "子小节细节"])
        # "## 故障根因" spans through its nested "### 子小节细节"
        self.assertEqual(outline_view["headings"][0]["start_line"], 3)
        self.assertEqual(outline_view["headings"][0]["end_line"], 9)
        self.assertEqual(outline_view["headings"][1]["start_line"], 10)
        self.assertEqual(outline_view["headings"][1]["end_line"], 15)

        sec_view = self.engine.format_record_view(rec, section="故障根因")
        self.assertEqual(sec_view["view_mode"], "section")
        self.assertIn("proc_pid_rusage", sec_view["slice"])
        self.assertNotIn("第一层路由说明", sec_view["slice"])

        lines_view = self.engine.format_record_view(rec, lines="10:12")
        self.assertEqual(lines_view["start_line"], 10)
        self.assertEqual(lines_view["end_line"], 12)
        self.assertIn("proc_pid_rusage", lines_view["slice"])
        with self.assertRaises(ValueError):
            self.engine.format_record_view(rec, lines="12:5")

        around_view = self.engine.format_record_view(rec, around="proc_pid_rusage", context_lines=1)
        self.assertEqual(around_view["view_mode"], "around")
        self.assertEqual(len(around_view["matches"]), 1)
        self.assertEqual(around_view["matches"][0]["heading"], "## 故障根因")
        self.assertIn("补充排查结论", around_view["slice"])

    def test_hybrid_lexical_search_field_weights_bilingual_synonyms_quorum_and_dense_snippet(self) -> None:
        # 1. Field-weighted Pass 2 compound scoring: title/summary match beats high-recall scattered raw_memory
        noisy_raw = self.engine.upsert_record(
            self._rec(
                "noisy-status",
                slug="status-menubar-columns",
                title="Diagnosed Status menu-bar columns",
                summary="Fixed UI process columns.",
                raw_memory="查看菜单能耗进程列表，物理内存显示正常，无句柄泄漏。",
            ),
            write_markdown=False,
        )
        with self.engine._connect() as conn:
            conn.execute("UPDATE memories SET recall_count=25 WHERE id=?", (noisy_raw.id,))
            conn.commit()
        precise_leak = self.engine.upsert_record(
            self._rec(
                "worker-leak",
                slug="runner-worker-leak",
                title="测试进程内存泄漏禁令",
                summary="禁止运行隔离 worker 以防严重内存泄漏。",
            ),
            write_markdown=False,
        )
        leak_hits = self.engine.search("进程内存泄漏")
        self.assertGreaterEqual(len(leak_hits), 1)
        self.assertEqual(leak_hits[0].id, precise_leak.id)

        # 2. Bilingual / technical synonym expansion (Pass 2b)
        self.engine.upsert_record(
            self._rec(
                "api-quota",
                slug="api-rate-limit-check",
                title="Upstream API rate limit and quota check",
                summary="Inspect remaining API quota and 429 rate limit window via CLI.",
            ),
            write_markdown=False,
        )
        self.engine.upsert_record(
            self._rec(
                "capture-ui",
                slug="capturepad-toolbar",
                title="CapturePad 录屏工具栏气泡交互",
                summary="优化录屏工具栏气泡与剪贴板联动。",
            ),
            write_markdown=False,
        )
        self.engine.upsert_record(
            self._rec(
                "latency-doc",
                slug="edge-latency-mitigation",
                title="Edge node latency and jitter mitigation",
                summary="Bind physical interface en0 to measure true latency and jitter.",
            ),
            write_markdown=False,
        )
        self.assertIn("api-quota", [r.id for r in self.engine.search("接口 限流 配额")])
        self.assertIn("api-quota", [r.id for r in self.engine.search("额度 429")])
        self.assertIn("capture-ui", [r.id for r in self.engine.search("屏幕录制 悬浮工具栏")])
        self.assertIn("latency-doc", [r.id for r in self.engine.search("真实延迟 网络抖动")])

        # 3. Multi-token Quorum fallback (Pass 3) + strict single-token negative guards
        quorum_hits = self.engine.search("内存泄漏排查 未知堆栈采样词")
        self.assertIn("worker-leak", [r.id for r in quorum_hits])
        self.assertEqual(self.engine.search("不存在"), [])
        self.assertEqual(self.engine.search("旧误判"), [])
        self.assertEqual(self.engine.search("不存在的虚构功能测试"), [])
        self.assertEqual(self.engine.search("100_"), [])

        # 4. Dense multi-term sliding window snippet + match_line / match_heading / <=202 length guard
        long_doc = (
            "- [workspace: /repo/client-i18n]\n"
            "Antigravity 概览说明。\n\n"
            "## 汉化构建\n"
            + ("常规编译流水线说明。\n" * 80)
            + "\n## Apple Mail 技能\n"
            + "在 Antigravity 中通过本地 Apple Mail 脚本实现无窗口静默发信与归档。\n"
            + ("后续校验说明。\n" * 30)
        )
        self.engine.upsert_record(
            self._rec("long-agy", category="task_group", title="Antigravity 综合手册", summary=long_doc),
            write_markdown=False,
        )
        dense_hits = self.engine.search("Antigravity Apple Mail 静默发信")
        agy_hit = next(r for r in dense_hits if r.id == "long-agy")
        self.assertIn("静默发信", agy_hit.matched_snippet)
        self.assertLessEqual(len(agy_hit.matched_snippet), 202)
        self.assertEqual(agy_hit.match_heading, "## Apple Mail 技能")
        assert agy_hit.match_line is not None and agy_hit.body_lines is not None and agy_hit.body_chars is not None
        self.assertGreater(agy_hit.match_line, 80)
        self.assertGreater(agy_hit.body_lines, 100)
        self.assertEqual(agy_hit.body_chars, len(long_doc))

    def test_audit_extended_fields_unscoped_attach_manual_attach_and_consolidation_history_diff(self) -> None:
        existing_tool = self.root / "existing_local_tool.sh"
        existing_tool.write_text("#!/bin/sh\n", encoding="utf-8")

        l0_init = (
            "## User preferences\n- Keep concise.\n\n"
            "## General Tips\n- Check `~/existing_local_tool.sh` and `~/missing_ghost_script.sh`.\n"
            "- Ignore `/tmp/ephemeral_socket` and `<placeholder>/path`.\n\n"
            "## What's in Memory\n"
            "### SVG 动画 (`/repo/svg`)\n"
            "- L1 `MEMORY.md` → `# Task Group: 单文件 HTML/SVG 动画演示与本地 HTTP 预览约定`\n"
        )
        l1_init = (
            "# Task Group: 单文件 HTML/SVG 动画演示与本地 HTTP 预览约定\n"
            "- [workspace: /repo/svg]\n"
            "- 历史遗留：`/Applications/NonExistentGhostApp_98765.app` 截至 2025-05-01 尚未修好，待后续实测。\n"
            "- 近期记录：截至 2099-01-01 待实测（未来/近期不告警）。\n\n"
            "## 关联 L2 档案\n"
            "- SQLite 复盘：" + "、".join(f"`hot-linked-{i}`" for i in range(17)) + "\n\n"
            "# Task Group: AGY 专属章节\n"
            "- [applicability: agy_only]\n\n"
            "## 关联 L2 档案\n"
        )

        # Seed 17 linked hot rollouts + 1 unlinked hot rollout + 1 cold rollout
        now = int(time.time())
        for i in range(17):
            r = self.engine.upsert_record(
                self._rec(f"hot-linked-{i}", slug=f"hot-linked-{i}", workspace="/repo/svg", recall_count=5 + i),
                write_markdown=False,
                mark_consolidated=True,
            )
            with self.engine._connect() as conn:
                conn.execute("UPDATE memories SET recall_count=? WHERE id=?", (5 + i, r.id))
                conn.commit()
        hot_orphan = self.engine.upsert_record(
            self._rec("hot-unlinked-1", slug="hot-unlinked-1", workspace="", recall_count=9),
            write_markdown=False,
            mark_consolidated=True,
        )
        with self.engine._connect() as conn:
            conn.execute("UPDATE memories SET recall_count=9 WHERE id=?", (hot_orphan.id,))
            conn.commit()
        self.engine.upsert_record(
            self._rec("cold-old-1", slug="cold-old-1", created_at=now - 60 * 86400, valid_from=now - 60 * 86400),
            write_markdown=False,
            mark_consolidated=True,
        )

        # Seed 1 high-confidence unscoped record + 1 low-confidence unscoped record
        self.engine.upsert_record(
            self._rec(
                "unscoped-svg",
                slug="canvas-svg-html-http-preview",
                title="单文件 HTML/SVG 交互动画演示与本地 HTTP 预览页面",
                workspace="",
                tags=["html", "svg", "动画演示", "http"],
            ),
            write_markdown=False,
            mark_consolidated=True,
        )
        self.engine.upsert_record(
            self._rec("unscoped-chatter", slug="random-lunch-chat", title="随便聊聊午饭", workspace=""),
            write_markdown=False,
            mark_consolidated=True,
        )

        patch1 = ConsolidationPatch(
            updated_l0_summary=l0_init,
            updated_l1_handbook=l1_init,
            tips_list=["Check `~/existing_local_tool.sh` and `~/missing_ghost_script.sh`.", "Ignore `/tmp/ephemeral_socket` and `<placeholder>/path`."],
            preferences_list=["Keep concise."],
            changelog="first consolidation",
        )
        self.engine.apply_consolidation_patch(patch1, allow_shrink=True)

        audit = self.engine.audit_hierarchy()
        self.assertTrue(audit["healthy"])
        self.assertEqual(len(audit["hot_unpromoted"]), 15)
        self.assertEqual(audit["hot_unpromoted_total"], 18)
        self.assertEqual([x["id"] for x in audit["hot_unlinked"]], ["hot-unlinked-1"])
        self.assertEqual(len(audit["hot_runbook_candidates"]), 17)
        self.assertIn("cold-old-1", audit["cold_l2_ids"])
        self.assertEqual(audit["cold_l2_count"], len(audit["cold_l2_ids"]))
        self.assertEqual(audit["attachable_unscoped_count"], 1)
        self.assertEqual(audit["attachable_unscoped_records"][0]["id"], "unscoped-svg")

        drift_paths = {item["path"] for item in audit["stale_host_paths"]}
        self.assertIn("~/missing_ghost_script.sh", drift_paths)
        self.assertIn("/Applications/NonExistentGhostApp_98765.app", drift_paths)
        self.assertNotIn("~/existing_local_tool.sh", drift_paths)
        self.assertNotIn("/tmp/ephemeral_socket", drift_paths)
        self.assertEqual(len(audit["stale_temporal_notes"]), 1)
        self.assertIn("2025-05-01", audit["stale_temporal_notes"][0]["date"])

        # Default repair_hierarchy_links does NOT attach unscoped; include_unscoped=True attaches high-confidence only!
        rep_default = self.engine.repair_hierarchy_links(include_unscoped=False)
        self.assertFalse(rep_default["changed"])

        # Also verify cross-branch delegation when hierarchy.match_unscoped_task_group is present
        import trimemory.hierarchy as hier_mod

        def _fake_unscoped_hook(rec: MemoryRecord, _groups: object) -> tuple[str | None, int, int]:
            if rec.id == "unscoped-svg":
                return "单文件 HTML/SVG 动画演示与本地 HTTP 预览约定", 7, 1
            return None, 0, 0

        with patch.object(hier_mod, "match_unscoped_task_group", _fake_unscoped_hook, create=True):
            hook_audit = self.engine.audit_hierarchy()
            self.assertEqual(hook_audit["attachable_unscoped_records"][0]["topic_score"], 7)

        rep_unscoped = self.engine.repair_hierarchy_links(include_unscoped=True)
        self.assertTrue(rep_unscoped["changed"])
        self.assertEqual([x["id"] for x in rep_unscoped["attached_unscoped"]], ["unscoped-svg"])
        self.assertNotIn("random-lunch-chat", self.engine.read_l1_handbook())

        # Manual attach_record_to_group + applicability guard + idempotency
        codex_only_rec = self.engine.upsert_record(
            self._rec("codex-item", slug="codex-item", applicability="codex_only"),
            write_markdown=False,
            mark_consolidated=True,
        )
        with self.assertRaises(ValueError):
            self.engine.attach_record_to_group(codex_only_rec.id, "AGY 专属章节")
        att1 = self.engine.attach_record_to_group("hot-unlinked-1", "单文件 HTML/SVG 动画演示与本地 HTTP 预览约定")
        self.assertTrue(att1["changed"])
        att2 = self.engine.attach_record_to_group("hot-unlinked-1", "单文件 HTML/SVG 动画演示与本地 HTTP 预览约定")
        self.assertFalse(att2["changed"])
        self.assertTrue(att2["already_attached"])

        # Second consolidation to verify get_consolidation_history timeline & unified_diff
        l0_next = l0_init.replace("Keep concise.", "Keep concise.\n- Prefer deterministic checks.")
        patch2 = ConsolidationPatch(
            updated_l0_summary=l0_next,
            updated_l1_handbook=self.engine.read_l1_handbook(),
            tips_list=["Check `~/existing_local_tool.sh` and `~/missing_ghost_script.sh`.", "Ignore `/tmp/ephemeral_socket` and `<placeholder>/path`."],
            preferences_list=["Keep concise.", "Prefer deterministic checks."],
            changelog="added deterministic preference",
        )
        self.engine.apply_consolidation_patch(patch2, allow_shrink=True)

        hist = self.engine.get_consolidation_history(limit=10)
        self.assertEqual(hist["consolidation"]["changelog"], "added deterministic preference")
        self.assertGreaterEqual(len(hist["snapshots"]), 2)
        self.assertIn("+Prefer deterministic checks.", hist["l0_diff"].replace("+ - ", "+").replace("+- ", "+"))
        older_stamp = hist["snapshots"][-1]["stamp"]
        older_hist = self.engine.get_consolidation_history(stamp=older_stamp)
        self.assertEqual(older_hist["selected_stamp"], older_stamp)

    def test_purge_legacy_noise_calibrate_frontmatter_and_materialize_linked_sqlite_plus_codex_import(self) -> None:
        # 1. Seed SQLite-only noise, L1-referenced weekly-memory-governance, linked SQLite rollout, and frontmatter note
        self.engine.upsert_record(
            self._rec(
                "hw-1",
                slug="hello-world-automation",
                summary='Automation `5-hello-world` requested the exact reply "Hello World."',
            ),
            write_markdown=False,
            mark_consolidated=True,
        )
        self.engine.upsert_record(
            self._rec("tr-1", slug="test-response", summary="smoke test response"),
            write_markdown=False,
            mark_consolidated=True,
        )
        self.engine.upsert_record(
            self._rec("gov-keep", slug="weekly-memory-governance-2026-w40", summary="Referenced governance log"),
            write_markdown=False,
            mark_consolidated=True,
        )
        self.engine.upsert_record(
            self._rec("linked-sq", slug="linked-sqlite-rollout", workspace="/repo/core", summary="Important rollout"),
            write_markdown=False,
            mark_consolidated=True,
        )

        note_rel = "notes/2026-07-12T15-35-00-legacy-note.md"
        note_disk_path = self.home / note_rel
        raw_note_file = "---\ntitle: Legacy Note\n---\n# Legacy Note\n\nClean body without YAML header.\n"
        note_disk_path.write_text(raw_note_file, encoding="utf-8")
        note_sha = hashlib.sha256(raw_note_file.encode("utf-8")).hexdigest()
        late_import_ts = int(datetime(2026, 11, 8, 0, 0, 0, tzinfo=timezone.utc).timestamp())
        self.engine.upsert_record(
            MemoryRecord(
                id="legacy-note-id",
                source_agent="codex",
                slug="2026-07-12T15-35-00-legacy-note",
                category="note",
                title="Legacy Note",
                summary=raw_note_file,
                source_file=note_rel,
                created_at=late_import_ts,
                updated_at=late_import_ts,
                valid_from=late_import_ts,
                consolidated_at=late_import_ts,
                source_sha256=note_sha,
            ),
            write_markdown=False,
            preserve_consolidated=True,
        )

        l1_doc = (
            "# Task Group: Core Architecture\n"
            "- [workspace: /repo/core]\n\n"
            "## 关联 L2 档案\n"
            "- SQLite 复盘：`weekly-memory-governance-2026-w40`、`linked-sqlite-rollout`\n"
        )
        self.engine.apply_consolidation_patch(
            ConsolidationPatch(
                updated_l0_summary=self.engine.read_l0_summary("shared"),
                updated_l1_handbook=l1_doc,
                tips_list=[],
                preferences_list=[],
                changelog="seed l1",
            ),
            allow_shrink=True,
        )

        dry = self.engine.purge_legacy_noise_and_calibrate(dry_run=True, materialize_linked_sqlite=True)
        self.assertEqual(dry["archived_noise_count"], 2)
        self.assertEqual(self.engine.get_record("hw-1").is_active, 1)

        # Also verify reindex_from_markdown cleans residual YAML frontmatter on unchanged runbooks without marking dirty
        rb_rel = "runbooks/demo-clean/SKILL.md"
        rb_disk = self.home / rb_rel
        rb_disk.parent.mkdir(parents=True, exist_ok=True)
        raw_rb_text = "---\nname: demo-clean\n---\n# Demo Clean\n\nRunbook prose without YAML.\n"
        rb_disk.write_text(raw_rb_text, encoding="utf-8")
        rb_sha = hashlib.sha256(raw_rb_text.encode("utf-8")).hexdigest()
        self.engine.upsert_record(
            MemoryRecord(
                id="rb-dirty-header",
                source_agent="codex",
                slug="demo-clean",
                category="runbook",
                title="Demo Clean",
                summary=raw_rb_text,
                source_file=rb_rel,
                created_at=late_import_ts,
                updated_at=late_import_ts,
                valid_from=late_import_ts,
                consolidated_at=late_import_ts,
                source_sha256=rb_sha,
            ),
            write_markdown=False,
            preserve_consolidated=True,
        )
        self.engine.reindex_from_markdown()
        self.assertEqual(self.engine.get_record("rb-dirty-header").summary, "Runbook prose without YAML.")
        self.assertEqual(self.engine.count_dirty_records(), 0)

        applied = self.engine.purge_legacy_noise_and_calibrate(dry_run=False, materialize_linked_sqlite=True)
        self.assertEqual({x["id"] for x in applied["archived_noise"]}, {"hw-1", "tr-1"})
        self.assertEqual(self.engine.get_record("hw-1").is_active, 0)
        self.assertEqual(self.engine.get_record("tr-1").is_active, 0)
        self.assertEqual(self.engine.search("Hello World"), [])
        # Referenced governance record MUST stay active!
        self.assertEqual(self.engine.get_record("gov-keep").is_active, 1)

        # Disk note file bytes are untouched while SQLite created_at & summary are calibrated without marking dirty!
        self.assertEqual(note_disk_path.read_text(encoding="utf-8"), raw_note_file)
        fixed_note = self.engine.get_record("legacy-note-id")
        assert fixed_note is not None
        expected_ts = int(datetime(2026, 7, 12, 15, 35, 0, tzinfo=timezone.utc).timestamp())
        self.assertEqual(fixed_note.created_at, expected_ts)
        self.assertEqual(fixed_note.summary, "Clean body without YAML header.")
        self.assertEqual(self.engine.count_dirty_records(), 0)

        # Materialized SQLite-only rollout now has a disk file, preserves id/slug, and stays linked in audit!
        mat_rec = self.engine.get_record("linked-sqlite-rollout")
        assert mat_rec is not None and mat_rec.source_file is not None
        self.assertTrue((self.home / mat_rec.source_file).is_file())
        post_audit = self.engine.audit_hierarchy()
        self.assertTrue(post_audit["healthy"])
        self.assertEqual(post_audit["dangling_l1_refs"], [])
        self.assertEqual(post_audit["orphan_project_count"], 0)

        # 2. Verify codex_import filters fileless test/hello-world noise and parses note ISO timestamps + strips YAML
        src_snap = self.root / "codex_src"
        for sub in ("memories", "memories_v2"):
            (src_snap / sub / "rollout_summaries").mkdir(parents=True)
            (src_snap / sub / "extensions/ad_hoc/notes").mkdir(parents=True)
            (src_snap / sub / "memory_summary.md").write_text(
                "## User preferences\n\n## General Tips\n\n## What's in Memory\n", encoding="utf-8"
            )
        (src_snap / "memories/MEMORY.md").write_text("# Task Group: Demo\n\nBody.\n", encoding="utf-8")
        (src_snap / "memories_v2/extensions/ad_hoc/notes/2026-08-01T10-20-30-clean-note.md").write_text(
            "---\ntitle: Imported Clean\n---\n# Imported Clean\n\nStripped summary text.\n", encoding="utf-8"
        )
        schema = (
            "CREATE TABLE stage1_outputs (thread_id TEXT PRIMARY KEY, source_updated_at INTEGER, "
            "raw_memory TEXT, rollout_summary TEXT, rollout_slug TEXT, generated_at INTEGER, "
            "usage_count INTEGER, last_usage INTEGER)"
        )
        for db_name, rows in (
            ("memories_1.sqlite", []),
            (
                "memories_v2_1.sqlite",
                [
                    ("tid-real", 200, "raw", "# real rollout", "real-slug", 190, 0, None),
                    ("tid-hw", 200, "", "Hello World reply", "hello-world-automation", 190, 0, None),
                    ("tid-tr", 200, "", "test noise", "test-response", 190, 0, None),
                ],
            ),
        ):
            with contextlib.closing(sqlite3.connect(str(src_snap / db_name))) as c:
                c.execute(schema)
                c.executemany("INSERT INTO stage1_outputs VALUES (?,?,?,?,?,?,?,?)", rows)
                c.commit()

        mig_target = self.root / "mig_target"
        rep = migrate_from_codex(source_home=src_snap, target_home=mig_target)
        self.assertTrue(rep["passed"])
        mig_eng = StorageEngine(mig_target, read_only=True)
        self.assertEqual(mig_eng.get_record("tid-real").is_active, 1)
        self.assertEqual(mig_eng.get_record("tid-hw").is_active, 0)
        self.assertEqual(mig_eng.get_record("tid-tr").is_active, 0)
        imp_note = mig_eng.list_records(category="note")[0]
        self.assertEqual(imp_note.summary, "Stripped summary text.")
        self.assertEqual(
            imp_note.created_at,
            int(datetime(2026, 8, 1, 10, 20, 30, tzinfo=timezone.utc).timestamp()),
        )


if __name__ == "__main__":
    unittest.main()

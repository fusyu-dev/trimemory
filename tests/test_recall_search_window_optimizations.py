from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from trimemory.adapters.agy import AGYAdapter
from trimemory.adapters.base import extract_shell_recalled_l2_files, memory_root_prefixes
from trimemory.adapters.codex import CodexAdapter
from trimemory.config import AppConfig, IngestConfig
from trimemory.models import CanonicalTurn, MemoryRecord
from trimemory.pipelines.async_pipeline import run_scan
from trimemory.storage import StateManager, StorageEngine


class _SandboxTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="trimemory-opt2-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "mem_home"
        self.agy_brain = self.root / "agy_brain"
        self.codex_home = self.root / "codex_home"
        self.agy_brain.mkdir(parents=True, exist_ok=True)
        (self.codex_home / "sessions").mkdir(parents=True, exist_ok=True)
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
            instruction_targets=[],
            ingest=IngestConfig(
                enabled_adapters=["agy", "codex"],
                idle_seconds=0,
                agy_brain_dir=str(self.agy_brain),
                codex_home_dir=str(self.codex_home),
            ),
        )
        self.engine = StorageEngine(memory_home=self.home)
        self.state = StateManager(memory_home=self.home)


class SearchSegmentationTests(_SandboxTestCase):
    def test_cjk_ascii_glue_and_spaceless_cjk_compounds_with_negative_guards(self) -> None:
        self.engine.upsert_record(
            MemoryRecord(
                id="net-ping",
                slug="edge-ping-diagnosis",
                source_agent="codex",
                category="rollout",
                title="网络 伪 Ping 诊断",
                workspace="/repo/net",
                summary="虚拟 TUN 网卡伪造亚毫秒回复（伪 Ping），必须绑定物理网卡探测。",
            ),
            write_markdown=False,
        )
        self.engine.upsert_record(
            MemoryRecord(
                id="llm-vram",
                slug="gpu-llama3-vram",
                source_agent="agy",
                category="rollout",
                title="云端 Llama3.8 模型部署",
                workspace="/repo/gpu-bench",
                summary="Llama3.8 在 96GB 显存与 tmpfs 下通过 mmap 加载权重。",
            ),
            write_markdown=False,
        )
        self.engine.upsert_record(
            MemoryRecord(
                id="bridge-400k",
                slug="ctx-400k-bridge",
                source_agent="agy",
                category="note",
                title="长上下文 压缩桥接",
                workspace="/repo/ctx",
                summary="配置 400K 压缩 桥接以保留长上下文。",
            ),
            write_markdown=False,
        )
        self.engine.upsert_record(
            MemoryRecord(
                id="remote-hid",
                slug="remote-voice-bridge",
                source_agent="agy",
                category="rollout",
                title="RemoteBridge 蓝牙遥控器",
                workspace="/repo/remotebridge",
                summary="蓝牙 HID 遥控器 与本地 语音桥接 链路打通。",
            ),
            write_markdown=False,
        )
        self.engine.upsert_record(
            MemoryRecord(
                id="region-store",
                slug="region-store-support",
                source_agent="codex",
                category="rollout",
                title="跨区 商店账户审核",
                workspace="/repo/store",
                summary="跨区 商店 账号购买审核与 售后 工单跟进记录。",
            ),
            write_markdown=False,
        )

        self.assertEqual([r.id for r in self.engine.search("伪ping")], ["net-ping"])
        llm_hits = self.engine.search("Llama3.8显存")
        self.assertEqual([r.id for r in llm_hits], ["llm-vram"])
        self.assertIn("显存", llm_hits[0].matched_snippet)

        self.assertEqual([r.id for r in self.engine.search("400K压缩桥接")], ["bridge-400k"])
        self.assertEqual([r.id for r in self.engine.search("蓝牙遥控器语音桥接")], ["remote-hid"])
        self.assertEqual([r.id for r in self.engine.search("蓝牙与遥控器的语音桥接")], ["remote-hid"])
        self.assertEqual([r.id for r in self.engine.search("跨区商店售后")], ["region-store"])

        # Negative guards: 3-char exact CJK terms and absent compounds must still return [].
        self.assertEqual(self.engine.search("不存在"), [])
        self.assertEqual(self.engine.search("旧误判"), [])
        self.assertEqual(self.engine.search("不存在的虚构功能测试"), [])
        self.assertEqual(self.engine.search("100_"), [])

        # JSON raw_memory blobs remain excluded from segmented fallback too, while include_inactive works.
        self.engine.upsert_record(
            MemoryRecord(
                id="json-only-trap",
                slug="json-only-trap",
                source_agent="codex",
                category="rollout",
                title="Ordinary Title",
                summary="ordinary summary",
                raw_memory='{"secret": "伪ping 蓝牙遥控器语音桥接"}',
            ),
            write_markdown=False,
        )
        self.assertNotIn("json-only-trap", [r.id for r in self.engine.search("伪ping")])
        self.assertNotIn("json-only-trap", [r.id for r in self.engine.search("蓝牙遥控器语音桥接")])

        self.engine.archive_record("bridge-400k", active=False)
        self.assertEqual(self.engine.search("400K压缩桥接"), [])
        self.assertEqual([r.id for r in self.engine.search("400K压缩桥接", include_inactive=True)], ["bridge-400k"])

    def test_exact_pass1_outranks_segmented_pass2_and_segmented_beats_or_pass3(self) -> None:
        self.engine.upsert_record(
            MemoryRecord(
                id="exact-hit",
                slug="exact-hit",
                source_agent="codex",
                category="note",
                title="Exact",
                summary="包含 伪ping 完整词条。",
            ),
            write_markdown=False,
        )
        exact = self.engine.search("伪ping")
        self.assertEqual([r.id for r in exact], ["exact-hit"])

        self.engine.upsert_record(
            MemoryRecord(
                id="segmented-only",
                slug="segmented-only",
                source_agent="codex",
                category="note",
                title="Segmented",
                summary="包含 伪 和 ping 分开词条。",
            ),
            write_markdown=False,
        )
        # With exact-hit present, Pass 1 returns exact-hit directly (strictly higher score than Pass 2).
        exact_now = self.engine.search("伪ping")
        self.assertEqual([r.id for r in exact_now], ["exact-hit"])
        seg_only = self.engine.search("伪ping", source_agent="codex")
        self.assertEqual([r.id for r in seg_only], ["exact-hit"])


class OfflineRecallBackflowTests(_SandboxTestCase):
    def test_agy_and_codex_reads_increment_recall_count_idempotently_and_preserve_guards(self) -> None:
        rb = self.engine.upsert_record(
            MemoryRecord(
                id="rb-deploy",
                slug="deploy-guide",
                source_agent="manual",
                category="runbook",
                title="Deploy Guide",
                workspace="/repo/app",
                summary="Deploy steps.",
            ),
            mark_consolidated=True,
        )
        nt = self.engine.upsert_record(
            MemoryRecord(
                id="note-helper",
                slug="helper-note",
                source_agent="manual",
                category="note",
                title="Helper Note",
                workspace="/repo/app",
                summary="Helper notes.",
            ),
            mark_consolidated=True,
        )
        assert rb.source_file and nt.source_file
        nt_path = self.home / nt.source_file
        nt_bytes_before = nt_path.read_bytes()
        nt_consolidated_before = nt.consolidated_at
        nt_updated_before = nt.updated_at

        # Seed AGY session reading runbook via symlinked skills/ + note via run_command cat,
        # while ignoring write_file / rm / trimemory show / MEMORY.md.
        agy_tx = self.agy_brain / "conv-read-1" / ".system_generated" / "logs" / "transcript_full.jsonl"
        agy_tx.parent.mkdir(parents=True)
        skills_alias_path = str(self.home / "skills" / Path(rb.source_file).relative_to("runbooks"))
        note_abs_path = str(nt_path)
        agy_lines = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": 1000, "content": "查一下部署手册"},
            {
                "type": "PLANNER_RESPONSE",
                "content": "reading",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": skills_alias_path + "#L1-L5"}},
                    {"name": "read_file", "args": {"Path": str(self.home / "MEMORY.md")}},
                    {"name": "write_file", "args": {"Path": note_abs_path}},
                    {
                        "name": "run_command",
                        "args": {
                            "CommandLine": (
                                f"cat {note_abs_path} && "
                                f"rm -f {note_abs_path} && "
                                f"~/.local/bin/trimemory show {nt.id}"
                            )
                        },
                    },
                ],
            },
            {"type": "PLANNER_RESPONSE", "content": "只是咨询阅读，无新结论。"},
        ]
        agy_tx.write_text("".join(json.dumps(x) + "\n" for x in agy_lines), encoding="utf-8")
        os.utime(agy_tx, (time.time() - 30, time.time() - 30))

        # Seed Codex session reading the same note via JS exec_command.
        codex_tx = self.codex_home / "sessions" / "2026" / "11" / "17" / "rollout-read-1.jsonl"
        codex_tx.parent.mkdir(parents=True)
        codex_lines = [
            {"type": "session_meta", "payload": {"id": "codex-read-1", "cwd": "/repo/app"}},
            {
                "timestamp": 1100,
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "核对文档"}]},
            },
            {
                "timestamp": 1101,
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "input": f'tools.exec_command({{cmd:"sed -n \'1,20p\' {note_abs_path}"}})',
                },
            },
            {
                "timestamp": 1102,
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "final_answer",
                    "content": [{"type": "output_text", "text": "已核对。"}],
                },
            },
        ]
        codex_tx.write_text("".join(json.dumps(x) + "\n" for x in codex_lines), encoding="utf-8")

        class NoopStage1Provider:
            def generate_structured(self, **_kwargs):
                return {
                    "should_retain": False,
                    "category": "rollout",
                    "title": "",
                    "slug": "",
                    "tags": [],
                    "workspace": "",
                    "applicability": "universal",
                    "scope": "project",
                    "rollout_summary": "",
                    "extracted_tips": [],
                    "extracted_preferences": [],
                    "superseded_slugs": [],
                }

        res1 = run_scan(memory_home=self.home, config=self.cfg, provider_override=NoopStage1Provider())
        self.assertEqual(res1["status"], "ok")

        rb_after = self.engine.get_record("rb-deploy")
        nt_after = self.engine.get_record("note-helper")
        assert rb_after and nt_after
        self.assertEqual(rb_after.recall_count, 1)
        self.assertIsNotNone(rb_after.last_recalled_at)
        # Note read by both AGY session and Codex session -> 2
        self.assertEqual(nt_after.recall_count, 2)
        self.assertEqual(nt_after.consolidated_at, nt_consolidated_before)
        self.assertEqual(nt_after.updated_at, nt_updated_before)
        self.assertEqual(self.engine.count_dirty_records(), 0)
        self.assertEqual(nt_path.read_bytes(), nt_bytes_before)

        # Re-scanning the same session with bumped mtime does NOT double-count already-seen files.
        os.utime(agy_tx, (time.time() - 5, time.time() - 5))
        run_scan(memory_home=self.home, config=self.cfg, provider_override=NoopStage1Provider())
        self.assertEqual(self.engine.get_record("rb-deploy").recall_count, 1)
        self.assertEqual(self.engine.get_record("note-helper").recall_count, 2)

        # #nomem session must NOT count recalls even if it read a runbook.
        nomem_tx = self.agy_brain / "conv-nomem" / ".system_generated" / "logs" / "transcript_full.jsonl"
        nomem_tx.parent.mkdir(parents=True)
        nomem_lines = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": 1200, "content": "#nomem 私密读取"},
            {"type": "PLANNER_RESPONSE", "content": "read", "tool_calls": [{"name": "read_file", "args": {"Path": note_abs_path}}]},
        ]
        nomem_tx.write_text("".join(json.dumps(x) + "\n" for x in nomem_lines), encoding="utf-8")
        run_scan(memory_home=self.home, config=self.cfg, provider_override=NoopStage1Provider())
        self.assertEqual(self.engine.get_record("note-helper").recall_count, 2)

    def test_unignore_filters_old_and_timestampless_recalls_and_shell_helper_edge_cases(self) -> None:
        nt = self.engine.upsert_record(
            MemoryRecord(
                id="note-unignore",
                slug="unignore-note",
                source_agent="manual",
                category="note",
                title="Unignore Note",
                workspace="/repo/app",
                summary="Content.",
            ),
            mark_consolidated=True,
        )
        assert nt.source_file
        note_abs = str(self.home / nt.source_file)
        roots = memory_root_prefixes(self.home)
        self.assertEqual(extract_shell_recalled_l2_files(f"rm {note_abs}", roots), [])
        self.assertEqual(extract_shell_recalled_l2_files(f"trimemory show {note_abs}", roots), [])
        self.assertEqual(extract_shell_recalled_l2_files(f"cat {note_abs}", roots), [nt.source_file])

        tx = self.agy_brain / "conv-unig" / ".system_generated" / "logs" / "transcript_full.jsonl"
        tx.parent.mkdir(parents=True)
        lines = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": 100, "content": "old turn"},
            {"type": "PLANNER_RESPONSE", "content": "old read", "tool_calls": [{"name": "read_file", "args": {"Path": note_abs}}]},
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "no timestamp turn"},
            {"type": "PLANNER_RESPONSE", "content": "no ts read", "tool_calls": [{"name": "read_file", "args": {"Path": note_abs}}]},
        ]
        tx.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
        parsed_before = AGYAdapter(self.cfg).parse_session(tx, unignored_at=500.0)
        self.assertEqual(parsed_before.recalled_files, [])

        # Missing timestamp on Codex too must be excluded after unignore
        codex_tx = self.codex_home / "sessions" / "2026" / "11" / "17" / "rollout-unig.jsonl"
        codex_tx.parent.mkdir(parents=True)
        codex_tx.write_text(
            "".join(
                json.dumps(x) + "\n"
                for x in [
                    {"type": "session_meta", "payload": {"id": "c-unig", "cwd": "/repo/app"}},
                    {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "no ts"}]}},
                    {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "exec", "input": f"cat {note_abs}"}},
                ]
            ),
            encoding="utf-8",
        )
        self.assertEqual(CodexAdapter(self.cfg).parse_session(codex_tx, unignored_at=500.0).recalled_files, [])


class MultiWindowAndArtifactTests(_SandboxTestCase):
    def test_agy_preserves_exit_plan_and_latest_user_facing_artifacts_with_long_final_reply(self) -> None:
        conv_dir = self.agy_brain / "conv-art"
        tx = conv_dir / ".system_generated" / "logs" / "transcript_full.jsonl"
        tx.parent.mkdir(parents=True)
        plan_art = conv_dir / "implementation_plan.md"
        hidden_art = conv_dir / "internal_scratch.md"
        plain_md = conv_dir / "not_an_artifact.md"
        outside_md = self.root / "outside_secret.md"
        plan_art.write_text("# 实施计划\n最终版方案内容。", encoding="utf-8")
        hidden_art.write_text("internal only", encoding="utf-8")
        plain_md.write_text("plain markdown without ArtifactMetadata", encoding="utf-8")
        outside_md.write_text("outside file", encoding="utf-8")

        long_reply = "详细交付总结：" + ("已按既定边界完成核验并部署上线。" * 20)
        self.assertGreaterEqual(len(long_reply), 200)
        lines = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": 1000, "content": "先出计划"},
            {
                "type": "PLANNER_RESPONSE",
                "content": "拟定计划",
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": str(plan_art), "ArtifactMetadata": {"UserFacing": True}}},
                    {"name": "exit_plan_mode", "args": {"plan": "PLAN_TEXT_MUST_SURVIVE"}},
                ],
            },
            {"type": "PLANNER_RESPONSE", "content": long_reply},
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": 1005, "content": "修改计划并交付"},
            {
                "type": "PLANNER_RESPONSE",
                "content": "修订产物",
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": str(plan_art), "ArtifactMetadata": {"Summary": "Plan"}}},
                    {"name": "write_file", "args": {"Path": str(hidden_art), "ArtifactMetadata": {"UserFacing": False}}},
                    {"name": "write_file", "args": {"Path": str(plain_md)}},
                    {"name": "write_file", "args": {"Path": str(outside_md), "ArtifactMetadata": {"UserFacing": True}}},
                ],
            },
            {"type": "PLANNER_RESPONSE", "content": long_reply},
        ]
        tx.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines), encoding="utf-8")
        session = AGYAdapter(self.cfg).parse_session(tx)
        self.assertEqual(len(session.turns), 2)
        # Turn 0 retains exit_plan_mode despite long_reply >= 200, and does NOT duplicate plan_art (modified later in Turn 1).
        self.assertIn("PLAN_TEXT_MUST_SURVIVE", session.turns[0].assistant_text)
        self.assertNotIn("最终版方案内容。", session.turns[0].assistant_text)
        # Turn 1 attaches plan_art once and excludes UserFacing=False, non-artifact .md, and outside paths.
        self.assertIn("[Artifact: implementation_plan.md]", session.turns[1].assistant_text)
        self.assertIn("最终版方案内容。", session.turns[1].assistant_text)
        self.assertNotIn("internal only", session.turns[1].assistant_text)
        self.assertNotIn("plain markdown", session.turns[1].assistant_text)
        self.assertNotIn("outside file", session.turns[1].assistant_text)

    def test_multi_window_stable_slot_ids_cache_reuse_context_bridge_and_sibling_retirement(self) -> None:
        tx = self.agy_brain / "conv-win" / ".system_generated" / "logs" / "transcript_full.jsonl"
        tx.parent.mkdir(parents=True)
        lines_1 = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": 1000, "content": "问题一：分析日志"},
            {"type": "PLANNER_RESPONSE", "content": "窗口零已定位问题原因。", "created_at": 1001},
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": 1002, "content": "问题二：修复验证"},
            {"type": "PLANNER_RESPONSE", "content": "窗口一初版修复完成。", "created_at": 1003},
        ]
        tx.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines_1), encoding="utf-8")
        base_mtime = time.time() - 100
        os.utime(tx, (base_mtime, base_mtime))

        # Seed legacy/obsolete siblings for conv-win to verify retirement on multi-window commit
        for stale_id in ("agy:conv-win", "agy:conv-win@123456-w0", "agy:conv-win@w2"):
            self.engine.upsert_record(
                MemoryRecord(
                    id=stale_id,
                    slug="stale-" + stale_id.split("@")[-1],
                    source_agent="agy",
                    category="rollout",
                    title="Stale " + stale_id,
                    workspace="/repo/win",
                    summary="old stale record",
                ),
                write_markdown=False,
            )

        seen_prompts: list[str] = []

        class WindowProvider:
            def generate_structured(self, **kwargs):
                seen_prompts.append(kwargs["user_prompt"])
                idx = len(seen_prompts)
                return {
                    "should_retain": True,
                    "category": "rollout",
                    "title": f"结论 {idx}",
                    "slug": f"win-slug-{idx}",
                    "tags": ["win"],
                    "workspace": "/repo/win",
                    "applicability": "universal",
                    "scope": "project",
                    "rollout_summary": f"窗口摘要_{idx}_已核实",
                    "extracted_tips": [],
                    "extracted_preferences": [],
                    "superseded_slugs": [],
                }

        def split_by_turn(turns):
            # Each 2-turn window or 1-turn tail; keep w0=[t0], w1=[t1] initially, then w0=[t0], w1=[t1, t2]
            return [[turns[0]], turns[1:]] if len(turns) >= 2 else [turns]

        import trimemory.adapters.base as adapters_base

        cfg_agy = AppConfig(
            instruction_targets=[],
            ingest=IngestConfig(enabled_adapters=["agy"], idle_seconds=0, agy_brain_dir=str(self.agy_brain)),
        )
        with patch.object(adapters_base, "iter_turn_windows", split_by_turn):
            res1 = run_scan(memory_home=self.home, config=cfg_agy, provider_override=WindowProvider())

        self.assertEqual(res1["status"], "ok")
        self.assertEqual(res1["written"], 2)
        self.assertEqual(len(seen_prompts), 2)
        # Window 1 received Window 0 summary bridge
        self.assertNotIn("Prior window summaries", seen_prompts[0])
        self.assertIn("Prior window summaries", seen_prompts[1])
        self.assertIn("窗口摘要_1_已核实", seen_prompts[1])

        w0 = self.engine.get_record("agy:conv-win@w0")
        w1 = self.engine.get_record("agy:conv-win@w1")
        assert w0 and w1
        self.assertEqual(w0.is_active, 1)
        self.assertEqual(w1.is_active, 1)
        # Stale siblings retired!
        for stale_id in ("agy:conv-win", "agy:conv-win@123456-w0", "agy:conv-win@w2"):
            stale = self.engine.get_record(stale_id)
            assert stale is not None
            self.assertEqual(stale.is_active, 0)
            self.assertEqual(stale.clean_status, "superseded")

        # Give w1 recall heat and append a follow-up turn to w1 (w0 stays identical!).
        with self.engine._connect() as conn:
            conn.execute("UPDATE memories SET recall_count=5 WHERE id=?", ("agy:conv-win@w1",))
            conn.commit()
        mtime1 = tx.stat().st_mtime
        lines_2 = lines_1 + [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": 1004, "content": "追问：补充边界条件"},
            {"type": "PLANNER_RESPONSE", "content": "窗口一已补充完整边界。", "created_at": 1005},
        ]
        tx.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines_2), encoding="utf-8")
        os.utime(tx, (mtime1 + 20, mtime1 + 20))

        seen_prompts.clear()
        with patch.object(adapters_base, "iter_turn_windows", split_by_turn):
            res2 = run_scan(memory_home=self.home, config=cfg_agy, provider_override=WindowProvider())

        self.assertEqual(res2["status"], "ok")
        # w0 hit scan_window_cache -> only 1 LLM call for w1!
        self.assertEqual(len(seen_prompts), 1)
        self.assertIn("Prior window summaries", seen_prompts[0])
        self.assertIn("窗口摘要_1_已核实", seen_prompts[0])
        self.assertIn("补充边界条件", seen_prompts[0])

        w0_after = self.engine.get_record("agy:conv-win@w0")
        w1_after = self.engine.get_record("agy:conv-win@w1")
        assert w0_after and w1_after
        self.assertEqual(w0_after.is_active, 1)
        self.assertEqual(w1_after.is_active, 1)
        # In-place update preserved w1 recall_count
        self.assertEqual(w1_after.recall_count, 5)

        # Archiving w0 invalidates w0 cache and re-extracts into a non-colliding ID without resurrecting w0.
        self.engine.archive_record("agy:conv-win@w0", active=False)
        tx.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines_2), encoding="utf-8")
        os.utime(tx, (mtime1 + 40, mtime1 + 40))
        seen_prompts.clear()
        with patch.object(adapters_base, "iter_turn_windows", split_by_turn):
            res3 = run_scan(memory_home=self.home, config=cfg_agy, provider_override=WindowProvider())
        self.assertEqual(res3["status"], "ok")
        # w0 re-extracted (archived), w1 hit cache -> 1 LLM call for w0
        self.assertEqual(len(seen_prompts), 1)
        self.assertIn("问题一：分析日志", seen_prompts[0])
        archived_w0 = self.engine.get_record("agy:conv-win@w0")
        assert archived_w0 is not None
        self.assertEqual(archived_w0.is_active, 0)
        reborn = [r for r in self.engine.list_records(status="active") if r.id.startswith("agy:conv-win@") and r.id.endswith("-w0")]
        self.assertEqual(len(reborn), 1)
        self.assertEqual(self.engine.get_record("agy:conv-win@w1").is_active, 1)


if __name__ == "__main__":
    unittest.main()

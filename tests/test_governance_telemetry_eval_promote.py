from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib import error as url_error, request as url_request

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from _sandbox import IsolatedMemoryTestCase, REPO_ROOT

from trimemory.cli import main as cli_main
from trimemory.config import AppConfig, ProviderConfig, save_config
from trimemory.eval_harness import run_compare_eval, run_search_eval
from trimemory.models import MemoryRecord, ProviderError, SafetyGateError
from trimemory.pipelines import run_consolidate, run_promote_to_runbook
from trimemory.providers import LLMProvider, create_provider, summarize_provider_telemetry
from trimemory.rules import find_near_duplicate_l0_rules
from trimemory.storage import StorageEngine
from trimemory.strategies.three_tier import _l1_section_context
from trimemory.ui import create_ui_server


class _StubProvider(LLMProvider):
    def __init__(self, responses: list[dict[str, Any]] | dict[str, Any]):
        super().__init__(ProviderConfig(type="agy-cli", model="stub-model"))
        self._queue = list(responses) if isinstance(responses, list) else [responses]
        self.calls: list[dict[str, Any]] = []

    def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
        schema_name: str,
        timeout_sec: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append({"system_prompt": system_prompt, "user_prompt": user_prompt, "schema_name": schema_name})
        return self._queue.pop(0) if len(self._queue) > 1 else self._queue[0]


def _http_json(url: str, *, method: str = "GET", body: dict[str, Any] | None = None, host: str = "") -> tuple[int, dict[str, Any]]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers: dict[str, str] = {}
    if host:
        headers["Host"] = host
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = url_request.Request(url, data=data, headers=headers, method=method)
    try:
        with url_request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except url_error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        exc.close()
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"raw": raw}
        return exc.code, parsed


class GovernanceTelemetryEvalPromoteTests(IsolatedMemoryTestCase):
    def _seed_basic_memory(self) -> StorageEngine:
        engine = StorageEngine(memory_home=self.home)
        engine.ensure_seed_files()
        cfg = AppConfig(instruction_targets=[str(self.root / "AGENTS.md")])
        save_config(cfg, self.home)
        return engine

    def test_overloaded_l1_prompt_hint_and_failed_consolidate_recorded_in_last_runs(self) -> None:
        engine = self._seed_basic_memory()
        big_body = "\n".join(
            f"- 架构核验条目 {i}：用于构造超过四千字的超载章节正文以验证常规增量归并不会与三千字建议冲突。" * 2
            for i in range(60)
        )
        l1 = (
            "# Task Group: 大型客户端工程\n"
            f"- [workspace: {self.root / 'client'}]\n"
            "- [applicability: universal]\n\n"
            + big_body
            + "\n\n## 关联 L2 档案\n- 笔记与磁盘复盘：`rollouts/seed.md`\n"
        )
        (self.home / "knowledge_base" / "memory.md").write_text(l1, encoding="utf-8")
        dirty = MemoryRecord(
            id="agy:dirty-overload",
            source_agent="agy",
            slug="client-small-update",
            category="rollout",
            title="客户端增量排查",
            workspace=str(self.root / "client"),
            summary="新增一条增量排查结论。",
            raw_memory=json.dumps({"rollout_summary": "新增一条增量排查结论。", "scope": "project"}, ensure_ascii=False),
            applicability="universal",
        )
        engine.upsert_record(dirty, mark_consolidated=False)

        ctx, affected, _ = _l1_section_context(l1, engine.read_l0_summary(), [dirty], [])
        self.assertIn("大型客户端工程", affected)
        self.assertIn("既有超载章节禁止常规大幅删减", ctx)
        self.assertIn("严禁因 <=3000 字符一般建议而大幅删减撞门禁", ctx)

        # Simulate a model that still shrinks narrative below 50% -> SafetyGateError AND persisted in last_runs.json.
        shrinking_stub = _StubProvider({
            "updated_l0_summary": engine.read_l0_summary(),
            "updated_l0_agy": engine.read_l0_summary(),
            "updated_l0_codex": engine.read_l0_summary(),
            "updated_l1_handbook": (
                "# Task Group: 大型客户端工程\n"
                f"- [workspace: {self.root / 'client'}]\n"
                "- [applicability: universal]\n\n"
                "- 过度压缩后仅剩一句。\n"
            ),
            "tips_list": [],
            "preferences_list": [],
            "host_duplicate_l0_rules": [],
            "demoted_l0_rules": [],
            "changelog": "bad shrink",
        })
        with self.assertRaises(SafetyGateError):
            run_consolidate(
                memory_home=self.home,
                if_dirty=True,
                sync_targets=False,
                provider_override=shrinking_stub,
            )

        runs_file = self.home / "sync" / "last_runs.json"
        self.assertTrue(runs_file.is_file())
        runs = json.loads(runs_file.read_text(encoding="utf-8"))
        self.assertEqual(runs["consolidate"][0]["status"], "error")
        self.assertEqual(runs["consolidate"][0]["error_type"], "SafetyGateError")
        self.assertIn("大型客户端工程", runs["consolidate"][0]["error"])

        # Compact-group must NOT consume unrelated dirty records in queue.
        unrelated_dirty = engine.upsert_record(
            MemoryRecord(
                id="agy:unrelated-vps",
                source_agent="agy",
                slug="unrelated-vps-rollout",
                category="rollout",
                title="无关 VPS 复盘",
                workspace=str(self.root / "vps"),
                summary="这条无关脏记录绝不能被 compact-group 误标记为已归并。",
                raw_memory=json.dumps({"rollout_summary": "无关 VPS 复盘。", "scope": "project"}, ensure_ascii=False),
            ),
            mark_consolidated=False,
        )
        compact_stub = _StubProvider({
            "updated_l0_summary": engine.read_l0_summary(),
            "updated_l0_agy": engine.read_l0_summary(),
            "updated_l0_codex": engine.read_l0_summary(),
            "updated_l1_handbook": (
                "# Task Group: 大型客户端工程\n"
                f"- [workspace: {self.root / 'client'}]\n"
                "- [applicability: universal]\n\n"
                + "\n".join(f"- 精炼后的核心架构要点 {i}，保留足够篇幅满足 30% 与 200 字符门槛。" * 3 for i in range(25))
                + "\n\n## 关联 L2 档案\n- 笔记与磁盘复盘：`rollouts/seed.md`\n"
            ),
            "tips_list": [],
            "preferences_list": [],
            "host_duplicate_l0_rules": [],
            "demoted_l0_rules": [],
            "changelog": "compacted client group only",
        })
        res_cg = run_consolidate(
            memory_home=self.home,
            compact_group="大型客户端工程",
            sync_targets=False,
            provider_override=compact_stub,
        )
        self.assertEqual(res_cg["status"], "ok")
        self.assertEqual(res_cg["processed_count"], 0)
        reloaded_unrelated = engine.get_record(unrelated_dirty.id)
        self.assertIsNotNone(reloaded_unrelated)
        self.assertIsNone(reloaded_unrelated.consolidated_at)

    def test_provider_telemetry_wiring_without_env_and_summary_aggregation(self) -> None:
        self._seed_basic_memory()
        cfg = ProviderConfig(type="openai-responses", model="gpt-test", base_url="http://127.0.0.1:1/v1")

        # Explicitly clear TRIMEMORY_HOME to verify explicit provider.memory_home wiring works standalone.
        with patch.dict(os.environ, {"TRIMEMORY_HOME": ""}, clear=False):
            provider = create_provider(cfg, memory_home=self.home)
            self.assertEqual(provider.memory_home, self.home)
            fake_body = json.dumps({
                "output_text": json.dumps({"ok": True}),
                "usage": {"input_tokens": 1200, "output_tokens": 340},
            })
            with patch("trimemory.providers.openai_responses.post_json", return_value=(fake_body, "application/json")):
                out = provider.generate_structured(
                    system_prompt="sys",
                    user_prompt="usr",
                    json_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
                    schema_name="stage1_extraction",
                )
            self.assertEqual(out, {"ok": True})

            with patch(
                "trimemory.providers.openai_responses.post_json",
                side_effect=ProviderError("Provider HTTP error: 503", retryable=True),
            ):
                with self.assertRaises(ProviderError):
                    provider.generate_structured(
                        system_prompt="sys",
                        user_prompt="usr",
                        json_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
                        schema_name="memory_consolidation",
                    )

        tel_path = self.home / "sync" / "logs" / "provider_telemetry.jsonl"
        self.assertTrue(tel_path.is_file())
        summary = summarize_provider_telemetry(self.home)
        self.assertEqual(summary["total_calls"], 2)
        self.assertEqual(summary["ok_calls"], 1)
        self.assertEqual(summary["error_calls"], 1)
        self.assertEqual(summary["total_input_tokens"], 1200)
        self.assertEqual(summary["total_output_tokens"], 340)
        self.assertIn("stage1_extraction", summary["by_schema"])
        self.assertIn("memory_consolidation", summary["by_schema"])
        self.assertEqual(summary["by_schema"]["memory_consolidation"]["errors"], 1)

    def test_stale_host_paths_respects_backtick_spaces_and_negated_context(self) -> None:
        engine = self._seed_basic_memory()
        existing_spaced = self.root / "My App 中文.app"
        existing_spaced.mkdir(parents=True, exist_ok=True)
        missing_spaced = self.root / "Missing App 中文.app"
        negated_missing = self.root / "removed-sidecar"
        real_missing = self.root / "still-referenced-but-gone.sh"

        # Use /Users/... or ~/... prefixes recognized by _scan_host_and_temporal_drift.
        l1 = (
            "# Task Group: 路径漂移测试\n"
            "- [applicability: universal]\n\n"
            f"- 真实存在的带空格应用：`~/{existing_spaced.name}`。\n"
            f"- 真实缺失的带空格应用：`~/{missing_spaced.name}`。\n"
            f"- 显式否定历史事实：原 `~/{negated_missing.name}` 已于 2026-11-06 移除；另 `~/.claude/projects` 不存在。\n"
            f"- 真正漂移的脚本路径：`~/{real_missing.name}` 仍作为当前入口引用。\n\n"
            "## 关联 L2 档案\n"
        )
        (self.home / "knowledge_base" / "memory.md").write_text(l1, encoding="utf-8")
        audit = engine.audit_hierarchy()
        reported_paths = {item["path"] for item in audit["stale_host_paths"]}

        self.assertNotIn(f"~/{existing_spaced.name}", reported_paths)
        self.assertNotIn("~/My", reported_paths)
        self.assertNotIn(f"~/{negated_missing.name}", reported_paths)
        self.assertNotIn("~/.claude/projects", reported_paths)
        self.assertIn(f"~/{missing_spaced.name}", reported_paths)
        self.assertIn(f"~/{real_missing.name}", reported_paths)

    def test_near_duplicate_l0_detection_and_ui_dedupe_endpoint(self) -> None:
        engine = self._seed_basic_memory()
        r1 = "Antigravity 长上下文流停滞排查：长会话（18万+ tokens 且缓存未命中）若发生界面静默卡死，排查会话 `.db` 与 `transcript_full.jsonl` 是否出现 `5m0s` 流空闲超时。"
        r2 = "Antigravity 长会话（18万+ tokens 且缓存未命中）若出现界面静默卡死，排查会话 .db 与 transcript_full.jsonl 是否发生 5m0s 流空闲超时。"
        engine.save_rules(tips=[r1, r2], preferences=[], view="agy_only")

        audit = engine.audit_hierarchy()
        pairs = audit.get("near_duplicate_l0_rules", [])
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0]["edit_view"], "agy_only")
        self.assertGreaterEqual(pairs[0]["ratio"], 0.7)

        # Direct helper sanity check: distinct rules produce zero pairs.
        self.assertEqual(find_near_duplicate_l0_rules({"shared": "## General Tips\n- 规则一：代理重启\n- 规则二：数据库备份\n"}), [])

        server = create_ui_server(memory_home=self.home, port=0)
        self.addCleanup(server.server_close)
        port = server.server_address[1]
        host = f"127.0.0.1:{port}"
        import threading
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(server.shutdown)

        # Low-overlap pair must be rejected.
        code_bad, _ = _http_json(
            f"http://{host}/api/rules/dedupe",
            method="POST",
            host=host,
            body={"view": "agy_only", "section": "tips", "keep_rule": r1, "remove_rule": "完全无关的规则"},
        )
        self.assertEqual(code_bad, 400)

        code_ok, resp = _http_json(
            f"http://{host}/api/rules/dedupe",
            method="POST",
            host=host,
            body={"view": "agy_only", "section": "tips", "keep_rule": r1, "remove_rule": r2, "sync": False},
        )
        self.assertEqual(code_ok, 200)
        self.assertEqual(resp["removed_from"], "agy_only")
        self.assertEqual(len(resp["audit"]["near_duplicate_l0_rules"]), 0)
        agy_after = engine.get_rules("agy_only")
        self.assertEqual(len(agy_after["tips"]), 1)
        self.assertEqual(agy_after["tips"][0], r1)

    def test_search_eval_and_compare_eval_and_cold_archive(self) -> None:
        engine = self._seed_basic_memory()
        old_ts = int(time.time()) - 120 * 86400
        rec_hot = MemoryRecord(
            id="rec-edge-latency",
            source_agent="agy",
            slug="edge-tokyo-route-latency",
            category="rollout",
            title="东京边缘节点路由抖动诊断",
            workspace="/work/edge-node",
            summary="实测 en0 物理网卡绑定排查 TUN 虚拟网卡伪造延迟与基线。",
            raw_memory="实测 en0 物理网卡绑定排查 TUN 虚拟网卡伪造延迟与基线。",
            created_at=old_ts,
            updated_at=old_ts,
            recall_count=12,
        )
        rec_cold_unlinked = MemoryRecord(
            id="rec-cold-unlinked",
            source_agent="codex",
            slug="ancient-draft-experiment",
            category="note",
            title="历史零散草稿记录",
            workspace="",
            summary="很久以前的一次临时草稿，从未被召回也未挂接 L1。",
            raw_memory="很久以前的一次临时草稿，从未被召回也未挂接 L1。",
            created_at=old_ts,
            updated_at=old_ts,
            recall_count=0,
        )
        rec_cold_linked = MemoryRecord(
            id="rec-cold-linked",
            source_agent="codex",
            slug="linked-cold-rollout",
            category="rollout",
            title="已挂入 L1 的历史复盘",
            workspace="/work/edge-node",
            summary="虽然零召回但已挂入 L1 章节。",
            raw_memory="虽然零召回但已挂入 L1 章节。",
            created_at=old_ts,
            updated_at=old_ts,
            recall_count=0,
        )
        saved_hot = engine.upsert_record(rec_hot, mark_consolidated=True)
        engine.upsert_record(rec_cold_unlinked, mark_consolidated=True)
        saved_linked = engine.upsert_record(rec_cold_linked, mark_consolidated=True)

        l1 = (
            "# Task Group: 边缘节点运维\n"
            "- [workspace: /work/edge-node]\n"
            "- [applicability: universal]\n\n"
            "- 线路诊断核心要点。\n\n"
            "## 关联 L2 档案\n"
            f"- 笔记与磁盘复盘：`{saved_hot.source_file}`、`{saved_linked.source_file}`\n"
        )
        (self.home / "knowledge_base" / "memory.md").write_text(l1, encoding="utf-8")

        # 1. Search eval (auto synthetic & custom golden).
        auto_eval = run_search_eval(self.home, top_k=5, sample_limit=10)
        self.assertEqual(auto_eval["mode"], "auto_synthetic")
        self.assertGreaterEqual(auto_eval["query_count"], 2)
        self.assertGreaterEqual(auto_eval["recall_at_k"], 0.6)

        golden_eval = run_search_eval(
            self.home,
            queries=[{"query": "TUN 物理网卡 伪造延迟", "expected_ids": ["rec-edge-latency"], "workspace": "/work/edge-node"}],
            top_k=3,
        )
        self.assertEqual(golden_eval["mode"], "custom_golden")
        self.assertEqual(golden_eval["recall_at_1"], 1.0)
        self.assertEqual(golden_eval["mrr"], 1.0)

        # 2. Cold archive protects linked L1 record and hot record, only archiving unlinked aged record.
        dry_cold = engine.archive_cold_records(min_age_days=90, only_unlinked=True, dry_run=True)
        self.assertEqual(dry_cold["archived_count"], 1)
        self.assertEqual(dry_cold["archived"][0]["id"], "rec-cold-unlinked")
        self.assertEqual(engine.get_record("rec-cold-unlinked").is_active, 1)

        real_cold = engine.archive_cold_records(min_age_days=90, only_unlinked=True, dry_run=False)
        self.assertEqual(real_cold["archived_count"], 1)
        self.assertEqual(engine.get_record("rec-cold-unlinked").is_active, 0)
        self.assertEqual(engine.get_record("rec-cold-linked").is_active, 1)
        self.assertEqual(engine.get_record("rec-edge-latency").is_active, 1)

        # 3. Compare eval in isolated sandboxes leaves host untouched.
        base_stub = _StubProvider({
            "updated_l0_summary": engine.read_l0_summary(),
            "updated_l0_agy": engine.read_l0_summary(),
            "updated_l0_codex": engine.read_l0_summary(),
            "updated_l1_handbook": "",
            "tips_list": [],
            "preferences_list": [],
            "host_duplicate_l0_rules": [],
            "demoted_l0_rules": [],
            "changelog": "base ok",
        })
        cand_stub = _StubProvider({
            "updated_l0_summary": engine.read_l0_summary(),
            "updated_l0_agy": engine.read_l0_summary(),
            "updated_l0_codex": engine.read_l0_summary(),
            "updated_l1_handbook": "",
            "tips_list": [],
            "preferences_list": [],
            "host_duplicate_l0_rules": [],
            "demoted_l0_rules": [],
            "changelog": "cand ok",
        })
        cmp_res = run_compare_eval(
            memory_home=self.home,
            compare_model="gemini-alt-model",
            compare_effort="medium",
            sample_limit=1,
            baseline_provider_override=base_stub,
            candidate_provider_override=cand_stub,
        )
        self.assertEqual(cmp_res["candidate_model"], "gemini-alt-model")
        self.assertEqual(cmp_res["candidate_effort"], "medium")
        self.assertTrue(cmp_res["comparison"]["both_gates_passed"])

    def test_promote_to_runbook_dry_run_apply_and_supersede(self) -> None:
        engine = self._seed_basic_memory()
        src = engine.upsert_record(
            MemoryRecord(
                id="rec-hot-triage",
                source_agent="agy",
                slug="edgerelay-upgrade-rollout",
                category="rollout",
                title="EdgeRelay 原子升级排障",
                workspace="/work/edgerelay",
                summary="使用 launchctl kickstart -k 原子重启 local.edgerelay 并核验二进制版本。",
                raw_memory=json.dumps({"rollout_summary": "使用 launchctl kickstart -k 原子重启 local.edgerelay。"}, ensure_ascii=False),
                recall_count=18,
            ),
            mark_consolidated=True,
        )
        l1 = (
            "# Task Group: EdgeRelay 运维\n"
            "- [workspace: /work/edgerelay]\n"
            "- [applicability: universal]\n\n"
            "- 仅通过 local.edgerelay 原子重启。\n\n"
            "## 关联 L2 档案\n"
            f"- 笔记与磁盘复盘：`{src.source_file}`\n"
        )
        (self.home / "knowledge_base" / "memory.md").write_text(l1, encoding="utf-8")

        promo_stub = _StubProvider({
            "title": "EdgeRelay 原子升级运维手册",
            "slug": "edgerelay-atomic-upgrade",
            "summary": "标准化 EdgeRelay 二进制替换与 launchctl kickstart 原子重启步骤。",
            "runbook_markdown": (
                "# EdgeRelay 原子升级运维手册\n\n"
                "## 适用场景与触发条件\n升级本地 EdgeRelay 二进制或排查端口 9001 异常。\n\n"
                "## 前置检查\n核查 `go version -m` 与 `local.edgerelay` 状态。\n\n"
                "## 标准操作步骤\n1. 替换二进制后执行 `launchctl kickstart -k`。\n\n"
                "## 常见故障与回滚边界\n切勿使用废弃 `com.edgerelay`。\n\n"
                "## 证据与参考来源\n来源：`edgerelay-upgrade-rollout`。\n"
            ),
            "tags": ["edgerelay", "launchctl"],
            "workspace": "/work/edgerelay",
            "applicability": "universal",
        })

        preview = run_promote_to_runbook(
            [src.id],
            dry_run=True,
            memory_home=self.home,
            provider_override=promo_stub,
        )
        self.assertEqual(preview["status"], "dry_run")
        self.assertEqual(preview["target_file"], "runbooks/edgerelay-atomic-upgrade/SKILL.md")
        self.assertFalse((self.home / "runbooks" / "edgerelay-atomic-upgrade" / "SKILL.md").exists())

        applied = run_promote_to_runbook(
            [src.id],
            supersede_sources=True,
            dry_run=False,
            memory_home=self.home,
            provider_override=promo_stub,
        )
        self.assertEqual(applied["status"], "ok")
        self.assertEqual(applied["attached_group"], "EdgeRelay 运维")
        self.assertEqual(applied["superseded_count"], 1)
        rb_path = self.home / "runbooks" / "edgerelay-atomic-upgrade" / "SKILL.md"
        self.assertTrue(rb_path.is_file())
        rb_text = rb_path.read_text(encoding="utf-8")
        # Ensure H1 title is not duplicated and structured body is written to disk markdown.
        self.assertEqual(rb_text.count("# EdgeRelay 原子升级运维手册"), 1)
        self.assertIn("## 标准操作步骤", rb_text)
        # Source archived and L1 repointed to new runbook.
        self.assertEqual(engine.get_record(src.id).is_active, 0)
        l1_after = engine.read_l1_handbook()
        self.assertIn("runbooks/edgerelay-atomic-upgrade/SKILL.md", l1_after)
        self.assertNotIn(src.source_file, l1_after)

    def test_ui_new_governance_endpoints_and_app_js_renderers(self) -> None:
        engine = self._seed_basic_memory()
        engine.upsert_record(
            MemoryRecord(
                id="rec-eval-1",
                source_agent="agy",
                slug="searxng-camoufox-stealth",
                category="rollout",
                title="SearXNG Camoufox 反爬回退策略",
                workspace="/work/searxng",
                summary="验证 Camoufox 动态抓取回退与容器热部署流程。",
                raw_memory="验证 Camoufox 动态抓取回退与容器热部署流程。",
                recall_count=5,
            ),
            mark_consolidated=True,
        )
        server = create_ui_server(memory_home=self.home, port=0)
        self.addCleanup(server.server_close)
        port = server.server_address[1]
        host = f"127.0.0.1:{port}"
        import threading
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(server.shutdown)

        code_s, stats_resp = _http_json(f"http://{host}/api/stats", host=host)
        self.assertEqual(code_s, 200)
        self.assertIn("telemetry", stats_resp)
        self.assertEqual(stats_resp["telemetry"]["total_calls"], 0)

        code_ev, ev_resp = _http_json(
            f"http://{host}/api/actions/eval-search",
            method="POST",
            host=host,
            body={"top_k": 5, "sample_limit": 10},
        )
        self.assertEqual(code_ev, 200)
        self.assertEqual(ev_resp["status"], "ok")
        self.assertGreaterEqual(ev_resp["query_count"], 1)

        code_pg, pg_resp = _http_json(
            f"http://{host}/api/actions/audit-purge",
            method="POST",
            host=host,
            body={"purge_noise": True, "prune_state": True, "archive_cold": True, "dry_run": True},
        )
        self.assertEqual(code_pg, 200)
        self.assertTrue(pg_resp["dry_run"])
        self.assertIn("archive_cold", pg_resp)

        # CLI `eval --mode search` read-only smoke test.
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["--home", str(self.home), "eval", "--mode", "search", "--top-k", "5"])
        self.assertEqual(rc, 0)
        cli_ev = json.loads(buf.getvalue())
        self.assertEqual(cli_ev["status"], "ok")

        # Verify app.js new renderers under Node VM (both EN and ZH modes).
        i18n_js = REPO_ROOT / "src" / "trimemory" / "ui" / "static" / "i18n.js"
        app_js = REPO_ROOT / "src" / "trimemory" / "ui" / "static" / "app.js"
        node_bin = None
        for cand in ("/opt/homebrew/bin/node", "/usr/local/bin/node", "node"):
            try:
                chk = subprocess.run([cand, "--version"], capture_output=True, text=True, check=False)
                if chk.returncode == 0:
                    node_bin = cand
                    break
            except OSError:
                continue
        if node_bin:
            script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const elements = {};
const makeEl = id => ({
  id, hidden: false, innerHTML: '', textContent: '', value: '', disabled: false, checked: false,
  classList: { toggle() {}, add() {}, remove() {} },
  addEventListener() {}, querySelector() { return null; }, querySelectorAll() { return []; },
});
const doc = {
  documentElement: { lang: 'en' },
  getElementById(id) { if (!elements[id]) elements[id] = makeEl(id); return elements[id]; },
  querySelector() { return null; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
const store = {};
const ctx = {
  document: doc,
  localStorage: { getItem: k => store[k] || null, setItem: (k, v) => { store[k] = String(v); } },
  window: { location: { hash: '' }, addEventListener() {} },
  globalThis: null,
  console, setTimeout, clearTimeout,
  __TRIMEMORY_TEST_NO_BOOT__: true,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);

// English default checks
ctx.renderTelemetryStrip({
  total_calls: 5, ok_calls: 4, error_calls: 1, p50_ms: 1200, p95_ms: 4800,
  total_input_tokens: 9000, total_output_tokens: 1500,
  by_schema: { stage1_extraction: { calls: 3, ok: 3, errors: 0, p95_ms: 1500 } }
});
assert.match(elements['telemetry-strip'].innerHTML, /5 calls/);
assert.match(elements['telemetry-strip'].innerHTML, /80\.0%/);
assert.match(elements['telemetry-strip'].innerHTML, /Stage-1 Extract/);

ctx.renderLastRunsStrip({
  scan: [{ status: 'ok', written: 1, skipped: 0, duration_ms: 500 }],
  consolidate: [{ status: 'error', error_type: 'SafetyGateError', error: 'refusing to erase or shrink L1 narrative: BigGroup', duration_ms: 3200 }]
});
assert.match(elements['last-runs-strip'].innerHTML, /run-error/);
assert.match(elements['last-runs-strip'].innerHTML, /SafetyGateError/);
assert.match(elements['last-runs-strip'].innerHTML, /BigGroup/);

const ndHtmlEn = ctx.buildNearDupHtml([{
  view: 'agy', edit_view: 'agy_only', section: 'tips', ratio: 0.86,
  rule_a: 'Rule A', rule_b: 'Rule B', a_in_shared: false, b_in_shared: false, recommended_keep: 'a'
}]);
assert.match(ndHtmlEn, /86%/);
assert.match(ndHtmlEn, /Keep This/);

// Chinese live switch checks
ctx.setUiLang('zh');
ctx.renderTelemetryStrip({
  total_calls: 5, ok_calls: 4, error_calls: 1, p50_ms: 1200, p95_ms: 4800,
  total_input_tokens: 9000, total_output_tokens: 1500,
  by_schema: { stage1_extraction: { calls: 3, ok: 3, errors: 0, p95_ms: 1500 } }
});
assert.match(elements['telemetry-strip'].innerHTML, /近 5 次/);
assert.match(elements['telemetry-strip'].innerHTML, /Stage-1 提取/);
const ndHtmlZh = ctx.buildNearDupHtml([{
  view: 'agy', edit_view: 'agy_only', section: 'tips', ratio: 0.86,
  rule_a: '规则 A', rule_b: '规则 B', a_in_shared: false, b_in_shared: false, recommended_keep: 'a'
}]);
assert.match(ndHtmlZh, /保留此条、删另一条/);

ctx.renderAuditToolResult('eval-search', { query_count: 10, top_k: 5, recall_at_1: 0.9, recall_at_k: 1.0, mrr: 0.95, p50_ms: 1.2, p95_ms: 3.4, misses: [] });
assert.match(elements['audit-tool-result'].innerHTML, /90\.0%/);
assert.match(elements['audit-tool-result'].innerHTML, /100\.0%/);
"""
            proc = subprocess.run([node_bin, "-e", script, str(i18n_js), str(app_js)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trimemory.cli import main
from trimemory.config import AppConfig
from trimemory.models import CanonicalSession, CanonicalTurn, ConsolidationPatch, MemoryRecord
from trimemory.pipelines.async_pipeline import _record_from_result
from trimemory.pipelines import run_consolidate, run_remember
from trimemory.storage import StorageEngine
from trimemory.strategies import get_strategy
from trimemory.strategies.three_tier import ACTIVE_STAGE1_SCHEMA, CONSOLIDATION_SCHEMA, STAGE1_SCHEMA
try:
    from tests._sandbox import IsolatedMemoryTestCase
except ImportError:
    from _sandbox import IsolatedMemoryTestCase
from trimemory.sync_targets import infer_target_view, sync_instruction_targets


class SandboxTest(IsolatedMemoryTestCase):
    TEMP_PREFIX = "trimemory-views-"

    def record(self, key, *, applicability="universal", category="tip", workspace="", rules=None):
        return MemoryRecord(id=key, source_agent="codex", slug=key, category=category, title=key,
                            workspace=workspace, applicability=applicability,
                            summary="sharedkeyword 网络 " + key,
                            raw_memory=json.dumps(rules or {}, ensure_ascii=False))


class StorageViewTests(SandboxTest):
    def test_legacy_database_upgrade_and_normalization(self):
        db = self.home / "storage/memory.sqlite"
        db.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(str(db))) as conn, conn:
            conn.executescript("""
                CREATE TABLE memories (
                  id TEXT PRIMARY KEY, source_agent TEXT NOT NULL DEFAULT 'agy', slug TEXT NOT NULL,
                  category TEXT NOT NULL, title TEXT NOT NULL, workspace TEXT NOT NULL DEFAULT '',
                  tags TEXT NOT NULL DEFAULT '[]', summary TEXT NOT NULL, raw_memory TEXT NOT NULL DEFAULT '',
                  source_file TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                  consolidated_at INTEGER, recall_count INTEGER NOT NULL DEFAULT 0, last_recalled_at INTEGER,
                  valid_from INTEGER NOT NULL, valid_to INTEGER, is_active INTEGER NOT NULL DEFAULT 1,
                  clean_status TEXT NOT NULL DEFAULT 'active'
                );
                INSERT INTO memories(id,slug,category,title,summary,created_at,updated_at,valid_from)
                VALUES('legacy','legacy','tip','legacy','old record',1,1,1);
            """)
        engine = StorageEngine(self.home)
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            self.assertIn("applicability", [row[1] for row in conn.execute("PRAGMA table_info(memories)")])
            self.assertEqual(conn.execute("SELECT applicability FROM memories WHERE id='legacy'").fetchone()[0], "unknown")
        self.assertEqual(engine.get_record("legacy").applicability, "unknown")
        saved = engine.upsert_record(self.record("invalid", applicability="bad"))
        self.assertEqual(saved.applicability, "unknown")
        with contextlib.closing(sqlite3.connect(str(db))) as conn, conn:
            conn.execute("UPDATE memories SET applicability='' WHERE id='legacy'")
        self.assertEqual(StorageEngine(self.home).get_record("legacy").applicability, "unknown")
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            self.assertEqual(conn.execute("SELECT applicability FROM memories WHERE id='legacy'").fetchone()[0], "unknown")

    def test_search_list_filters_apply_before_limit_and_to_inactive(self):
        engine = StorageEngine(self.home)
        for scope in ("universal", "agy_only", "codex_only", "unknown"):
            engine.upsert_record(self.record(scope, applicability=scope))
        engine.archive_record("codex_only")
        self.assertEqual({r.id for r in engine.list_records(for_agent="agy", status="all")}, {"universal", "agy_only", "unknown"})
        self.assertEqual({r.id for r in engine.list_records(for_agent="codex", status="all")}, {"universal", "codex_only", "unknown"})
        self.assertEqual([r.id for r in engine.list_records(applicability="agy_only")], ["agy_only"])
        self.assertEqual(engine.list_records(for_agent="codex", applicability="agy_only"), [])
        for query in ("sharedkeyword", "网络", "网络 sharedkeyword"):
            with self.subTest(query=query):
                self.assertEqual({r.id for r in engine.search(query, for_agent="agy", include_inactive=True)}, {"universal", "agy_only", "unknown"})
                self.assertEqual({r.id for r in engine.search(query, for_agent="codex", include_inactive=True)}, {"universal", "codex_only", "unknown"})
                self.assertEqual([r.id for r in engine.search(query, applicability="codex_only", include_inactive=True, limit=1)], ["codex_only"])
                self.assertEqual(engine.search(query, for_agent="agy", applicability="codex_only", include_inactive=True), [])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["search", "网络", "--for-agent", "agy", "--applicability", "agy_only"]), 0)
        self.assertEqual([r["id"] for r in json.loads(output.getvalue())["memories"]], ["agy_only"])

    def test_reindex_preserves_and_updates_frontmatter_and_task_group_metadata(self):
        engine = StorageEngine(self.home)
        item = engine.upsert_record(self.record("codex", applicability="codex_only"), mark_consolidated=True)
        path = self.home / item.source_file
        path.write_text(path.read_text().replace('applicability: "codex_only"', 'applicability: "agy_only"'), encoding="utf-8")
        handbook = self.home / "knowledge_base/memory.md"
        handbook.write_text("# Task Group: Scoped\n\n[applicability: codex_only]\n[workspace: /project]\n\n细节。\n", encoding="utf-8")
        engine.reindex_from_markdown()
        self.assertEqual(engine.get_record("codex").applicability, "agy_only")
        self.assertIsNone(engine.get_record("codex").consolidated_at)
        group = engine.list_records(category="task_group")[0]
        self.assertEqual((group.applicability, group.workspace), ("codex_only", "/project"))
        handbook.write_text("# Task Group: Scoped\n\n细节无元数据。\n", encoding="utf-8")
        engine.reindex_from_markdown()
        group = engine.get_record(group.id)
        self.assertEqual((group.applicability, group.workspace), ("codex_only", "/project"))
        engine.apply_consolidation_patch(ConsolidationPatch(updated_l0_summary="", updated_l1_handbook=
            "# Task Group: Scoped\n\n[applicability: agy_only]\n[workspace: /other]\n\n更新。\n"))
        group = engine.get_record(group.id)
        self.assertEqual((group.applicability, group.workspace), ("agy_only", "/other"))
        path.write_text(path.read_text().replace('applicability: "agy_only"', 'applicability: ""'), encoding="utf-8")
        engine.reindex_from_markdown()
        self.assertEqual(engine.get_record("codex").applicability, "unknown")

    def test_views_rules_routing_and_transaction_rollback(self):
        engine = StorageEngine(self.home)
        legacy = self.home / "index/memory_summary.md"
        legacy.write_text("## General Tips\n- shared\n\n## User preferences\n", encoding="utf-8")
        self.assertEqual(engine.read_l0_views(), {view: legacy.read_text() for view in ("shared", "agy", "codex")})
        engine.save_rules(tips=["shared"], preferences=["base"])
        engine.save_rules(tips=["shared", "agy private"], preferences=["base"], view="agy_only")
        engine.save_rules(tips=["shared", "codex private"], preferences=["base"], view="codex_only")
        self.assertEqual(engine.get_rules("agy")["tips"], ["shared", "agy private"])
        self.assertEqual(engine.get_rules("codex")["tips"], ["shared", "codex private"])
        self.assertEqual(engine.get_rules()["tips"], ["shared"])
        self.assertEqual((self.home / "index/summary_shared.md").read_text(), legacy.read_text())
        engine.save_rules(tips=["new shared"], preferences=["base"])
        self.assertEqual(engine.get_rules("agy")["tips"], ["new shared", "agy private"])
        self.assertEqual(engine.get_rules("codex")["tips"], ["new shared", "codex private"])
        rule_files = ("index/memory_summary.md", "index/summary_shared.md", "index/summary_agy.md",
                      "index/summary_codex.md", "index/agy_only_rules.json", "index/codex_only_rules.json",
                      "index/general_tips.json", "index/user_preferences.json")
        original_rules = {name: (self.home / name).read_bytes() for name in rule_files}
        from trimemory.storage.engine import _atomic_text
        failures = []
        def fail_rule_save(path, value):
            if path.name == "summary_codex.md" and not failures:
                failures.append(True)
                raise OSError("simulated rule save failure")
            _atomic_text(path, value)
        with patch("trimemory.storage.engine._atomic_text", side_effect=fail_rule_save):
            with self.assertRaises(OSError):
                engine.save_rules(tips=["failed update"], preferences=[])
        self.assertEqual({name: (self.home / name).read_bytes() for name in rule_files}, original_rules)
        targets = [self.root / ".gemini/config/AGENTS.md", self.root / ".codex/AGENTS.md", self.root / "other/AGENTS.md"]
        for target in targets:
            target.parent.mkdir(parents=True, exist_ok=True)
        result = sync_instruction_targets(l0_summary=engine.read_l0_summary(), l0_by_view=engine.read_l0_views(),
                                          targets=[str(path) for path in targets], memory_home=self.home)
        self.assertTrue(all(item["status"] == "updated" for item in result))
        agy_target_text = targets[0].read_text()
        self.assertIn(f"@[trimemory_agy]({self.home.resolve() / 'index/summary_agy.md'})", agy_target_text)
        self.assertIn("1. **L0 Routing (`index/summary_agy.md`)**", agy_target_text)
        self.assertIn("1. **L0 Routing (`index/summary_codex.md`)**", targets[1].read_text())
        self.assertIn("Progressive 3-tier memory recall", agy_target_text)
        self.assertIn("## 关联 L2 档案", agy_target_text)
        self.assertNotIn("remember --instruction", agy_target_text)
        self.assertNotIn("agy private", agy_target_text)
        self.assertNotIn("codex private", agy_target_text)
        self.assertIn("agy private", (self.home / "index/summary_agy.md").read_text())
        self.assertNotIn("codex private", (self.home / "index/summary_agy.md").read_text())
        self.assertIn("codex private", targets[1].read_text())
        self.assertNotIn("agy private", targets[1].read_text())
        self.assertNotIn("agy private", targets[2].read_text())
        self.assertNotIn("codex private", targets[2].read_text())
        self.assertEqual(infer_target_view(self.root / "Antigravity/config.md"), "agy")
        targets[1].write_text("", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["sync-instructions", "--target", str(targets[1])]), 0)
        self.assertIn("codex private", targets[1].read_text())
        self.assertNotIn("agy private", targets[1].read_text())
        engine.apply_consolidation_patch(ConsolidationPatch(
            updated_l0_summary=engine.read_l0_summary(), updated_l1_handbook="# Manual\n",
            updated_l0_agy="## General Tips\n- agy view\n", updated_l0_codex="## General Tips\n- codex view\n"))
        names = ("index/memory_summary.md", "index/summary_shared.md", "index/summary_agy.md",
                 "index/summary_codex.md", "index/agy_only_rules.json", "index/codex_only_rules.json",
                 "knowledge_base/memory.md", "index/general_tips.json",
                 "index/user_preferences.json", "index/consolidation_state.json")
        before = {name: (self.home / name).read_bytes() for name in names}
        failed = []
        def fail_once(path, value):
            if path.name == "summary_codex.md" and not failed:
                failed.append(True)
                raise OSError("simulated write failure")
            _atomic_text(path, value)
        with patch("trimemory.storage.engine._atomic_text", side_effect=fail_once):
            with self.assertRaises(OSError):
                engine.apply_consolidation_patch(ConsolidationPatch(
                    updated_l0_summary=engine.read_l0_summary(), updated_l1_handbook="# Changed\n",
                    updated_l0_agy="agy changed", updated_l0_codex="codex changed"))
        self.assertEqual({name: (self.home / name).read_bytes() for name in names}, before)

    def test_old_consolidation_patch_falls_back_to_shared_views(self):
        engine = StorageEngine(self.home)
        shared = "## General Tips\n- shared\n"
        engine.apply_consolidation_patch(ConsolidationPatch(updated_l0_summary=shared, updated_l1_handbook=""))
        self.assertEqual(engine.read_l0_views(), {view: shared for view in ("shared", "agy", "codex")})

    def test_compacted_targets_point_to_their_full_view(self):
        engine = StorageEngine(self.home)
        shared = "## General Tips\n- shared\n"
        long_l0 = "## General Tips\n" + "".join("- rule %d %s\n" % (i, "detail " * 50) for i in range(80))
        engine.apply_consolidation_patch(ConsolidationPatch(updated_l0_summary=shared, updated_l1_handbook="",
                                                           updated_l0_agy=long_l0, updated_l0_codex=long_l0))
        for view, target in (("agy", self.root / ".gemini/AGENTS.md"), ("codex", self.root / ".codex/AGENTS.md")):
            target.parent.mkdir(parents=True, exist_ok=True)
            result = sync_instruction_targets(l0_summary=shared, l0_by_view=engine.read_l0_views(),
                                              targets=[str(target)], memory_home=self.home, max_target_file_bytes=2500)
            self.assertTrue(result[0]["compacted"])
            self.assertIn("summary_" + view + ".md", target.read_text())
            self.assertIn("--for-agent " + view, target.read_text())


class StrategyViewTests(SandboxTest):
    def test_stage1_contract_defaults_and_propagation(self):
        strategy = get_strategy("three_tier")
        session = CanonicalSession("codex:test", "codex", "test", "/repo", "session", 0,
                                   [CanonicalTurn("verified", "result")])
        prompt = strategy.build_stage1_request(session).system_prompt
        active = strategy.build_active_remember_request("remember").system_prompt
        self.assertIn("routine git commits", prompt)
        for text in (prompt, active):
            for needle in ("Gate 1", "Gate 2", "Gate 3", "Gate 4", "~/.codex/agents/*.toml", "workspace"):
                self.assertIn(needle, text)
        strategy.set_language("zh")
        prompt_zh = strategy.build_stage1_request(session).system_prompt
        active_zh = strategy.build_active_remember_request("remember").system_prompt
        self.assertIn("常规 git commit", prompt_zh)
        for text in (prompt_zh, active_zh):
            for needle in ("第一关", "第二关", "第三关", "第四关", "~/.codex/agents/*.toml", "workspace"):
                self.assertIn(needle, text)
        strategy.set_language("auto")
        for schema in (STAGE1_SCHEMA, ACTIVE_STAGE1_SCHEMA):
            self.assertEqual(schema["properties"]["applicability"]["enum"], ["universal", "agy_only", "codex_only"])
            for prop in schema["properties"].values():
                if "enum" in prop:
                    self.assertTrue(all(isinstance(v, str) for v in prop["enum"]))
        self.assertIn("updated_l0_agy", CONSOLIDATION_SCHEMA["properties"])
        raw = {"should_retain": True, "category": "rollout", "title": "test", "slug": "test",
               "rollout_summary": "project details", "extracted_tips": ["project tip"]}
        self.assertEqual(strategy.parse_stage1_result(raw).applicability, "universal")
        raw["applicability"] = "codex_only"
        parsed = strategy.parse_stage1_result(raw, default_workspace="/repo")
        record = _record_from_result(parsed, record_id="codex:test", source_agent="codex")
        self.assertEqual((record.applicability, record.workspace), ("codex_only", "/repo"))

    def test_legacy_provider_view_defaults_match_shared(self):
        class Provider:
            def generate_structured(self, **kwargs):
                return {"updated_l0_summary": "## User preferences\n- preference\n\n## General Tips\n- tip\n",
                        "updated_l1_handbook": "", "tips_list": [], "preferences_list": [], "changelog": ""}
        result = get_strategy("three_tier").run_consolidation(
            provider=Provider(), dirty_records=[], current_l0_summary="", current_l1_handbook="")
        self.assertEqual(result.updated_l0_agy, result.updated_l0_summary)
        self.assertEqual(result.updated_l0_codex, result.updated_l0_summary)

    def test_scoped_rules_never_auto_promote_or_cross_views_and_survive_next_run(self):
        strategy = get_strategy("three_tier")
        shared = "## User preferences\n\n## General Tips\n- existing\n"
        project = self.record("project", category="rollout", workspace="/repo", rules={"extracted_tips": ["project tip"]})
        codex = self.record("remember-codex", applicability="codex_only", rules={"extracted_tips": ["codex tip"]})
        agy = self.record("remember-agy", applicability="agy_only", category="preference", rules={"extracted_preferences": ["agy preference"]})
        universal = self.record("global", rules={"extracted_tips": ["global tip"]})
        proposed = ("## User preferences\n- agy preference\n\n## General Tips\n- existing\n"
                    "- project tip\n  project detail\n- codex tip\n  client detail\n- global tip\n")
        class Provider:
            def generate_structured(self, **kwargs):
                self.kwargs = kwargs
                return {"updated_l0_summary": proposed, "updated_l0_agy": proposed, "updated_l0_codex": proposed,
                        "updated_l1_handbook": "# Task Group: Project\nproject detail\n",
                        "tips_list": ["project tip", "codex tip", "global tip"],
                        "preferences_list": ["agy preference"], "changelog": ""}
        provider = Provider()
        result = strategy.run_consolidation(provider=provider, dirty_records=[project, codex, agy, universal],
                                            current_l0_summary=shared, current_l1_handbook="")
        for text in (result.updated_l0_summary, result.updated_l0_agy, result.updated_l0_codex):
            self.assertIn("global tip", text)
            self.assertNotIn("project tip", text)
        self.assertNotIn("codex tip", result.updated_l0_summary)
        self.assertNotIn("agy preference", result.updated_l0_summary)
        self.assertNotIn("codex tip", result.updated_l0_agy)
        self.assertIn("agy preference", result.updated_l0_agy)
        self.assertNotIn("agy preference", result.updated_l0_codex)
        self.assertIn("codex tip", result.updated_l0_codex)
        self.assertIn("Project Sinking", provider.kwargs["system_prompt"])
        strategy.set_l0_views({"shared": result.updated_l0_summary, "agy": result.updated_l0_agy,
                               "codex": result.updated_l0_codex})
        class LegacyProvider:
            def generate_structured(self, **kwargs):
                self.kwargs = kwargs
                return {"updated_l0_summary": result.updated_l0_summary, "updated_l1_handbook": result.updated_l1_handbook,
                        "tips_list": [], "preferences_list": [], "changelog": ""}
        provider = LegacyProvider()
        again = strategy.run_consolidation(provider=provider, dirty_records=[], current_l0_summary=result.updated_l0_summary,
                                           current_l1_handbook=result.updated_l1_handbook)
        self.assertIn("现有 Codex L0", provider.kwargs["user_prompt"])
        self.assertIn("codex tip", again.updated_l0_codex)
        self.assertNotIn("codex tip", again.updated_l0_agy)
        self.assertIn("agy preference", again.updated_l0_agy)
        self.assertNotIn("agy preference", again.updated_l0_codex)

    def test_remember_then_daily_consolidation_routes_persistent_views(self):
        targets = [self.root / ".gemini/config/AGENTS.md", self.root / ".codex/AGENTS.md"]
        for target in targets:
            target.parent.mkdir(parents=True, exist_ok=True)
        config = AppConfig()
        config.instruction_targets = [str(target) for target in targets]
        class Provider:
            def generate_structured(self, **kwargs):
                if kwargs["schema_name"] == "active_remember":
                    return {"should_retain": True, "category": "tip", "title": "private rule",
                            "slug": "private-rule", "workspace": "", "rollout_summary": "codex private rule",
                            "applicability": "codex_only", "extracted_tips": ["codex private rule"]}
                return {"updated_l0_summary": "## User preferences\n\n## General Tips\n- shared rule\n",
                        "updated_l1_handbook": "# Memory\n", "tips_list": [], "preferences_list": [], "changelog": ""}
        provider = Provider()
        result = run_remember(instruction="codex private rule", source_agent="codex", memory_home=self.home,
                              config=config, stage1_provider_override=provider, stage2_provider_override=provider)
        self.assertEqual(result["record"]["applicability"], "codex_only")
        self.assertNotIn("codex private rule", targets[0].read_text())
        self.assertIn("codex private rule", targets[1].read_text())
        engine = StorageEngine(self.home)
        engine.upsert_record(self.record("pending", rules={"extracted_tips": ["new shared rule"]}))
        daily = run_consolidate(memory_home=self.home, config=config, provider_override=provider)
        self.assertEqual(daily["processed_count"], 1)
        self.assertIn("@[trimemory_agy]", targets[0].read_text())
        self.assertIn("new shared rule", (self.home / "index/summary_agy.md").read_text())
        self.assertNotIn("codex private rule", (self.home / "index/summary_agy.md").read_text())
        self.assertNotIn("codex private rule", targets[0].read_text())
        self.assertIn("codex private rule", targets[1].read_text())
        class RevokeProvider(Provider):
            def generate_structured(self, **kwargs):
                if kwargs["schema_name"] == "active_remember":
                    self.prompt = kwargs["user_prompt"]
                    return {"should_retain": True, "category": "note", "title": "remove private rule",
                            "slug": "remove-private-rule", "workspace": "", "rollout_summary": "remove private rule",
                            "applicability": "codex_only", "revoked_rules": ["codex private rule"]}
                return super().generate_structured(**kwargs)
        revoker = RevokeProvider()
        run_remember(instruction="remove private rule", source_agent="codex", memory_home=self.home,
                     config=config, stage1_provider_override=revoker, stage2_provider_override=provider)
        self.assertIn("codex private rule", revoker.prompt)
        self.assertNotIn("codex private rule", targets[1].read_text())

    def test_stage1_global_preference_inside_workspace_still_promotes_while_rollout_stays_l1(self):
        strategy = get_strategy("three_tier")
        global_pref = self.record(
            "pref-in-ws", category="preference", workspace="/Users/demo/repo",
            rules={"extracted_preferences": ["发给英文客服用纯英文"]},
        )
        proj_rollout = self.record(
            "rollout-in-ws", category="rollout", workspace="/Users/demo/repo",
            rules={"extracted_tips": ["单项目局部实现细节"]},
        )
        class Provider:
            def generate_structured(self, **kwargs):
                return {
                    "updated_l0_summary": "## User preferences\n\n## General Tips\n- 单项目局部实现细节\n",
                    "updated_l1_handbook": "# Task Group: Repo\n单项目局部实现细节\n",
                    "tips_list": ["单项目局部实现细节"],
                    "preferences_list": [],
                    "changelog": "",
                }
        patch_res = strategy.run_consolidation(
            provider=Provider(), dirty_records=[global_pref, proj_rollout],
            current_l0_summary="## User preferences\n\n## General Tips\n", current_l1_handbook="",
        )
        self.assertIn("发给英文客服用纯英文", patch_res.updated_l0_summary)
        self.assertIn("发给英文客服用纯英文", patch_res.updated_l0_agy)
        self.assertNotIn("单项目局部实现细节", patch_res.updated_l0_summary)
        self.assertNotIn("单项目局部实现细节", patch_res.updated_l0_agy)


class UIMultiViewTests(SandboxTest):
    def test_ui_views_rules_and_applicability_endpoints(self):
        import threading
        import urllib.request
        from trimemory.ui.server import create_ui_server

        agy_target = self.root / ".gemini/config/AGENTS.md"
        agy_target.parent.mkdir(parents=True, exist_ok=True)
        cfg = AppConfig()
        cfg.instruction_targets = [str(agy_target)]
        server = create_ui_server(memory_home=self.home, port=0, config=cfg)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        port = server.server_address[1]

        def req(path, method="GET", payload=None):
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            headers = {"Host": f"127.0.0.1:{port}"}
            if data is not None:
                headers["Content-Type"] = "application/json"
            r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
            with urllib.request.urlopen(r, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        req("/api/rules", "PUT", {"tips": ["通用红线"], "preferences": ["通用偏好"], "view": "shared", "sync": True})
        req("/api/rules", "PUT", {"tips": ["通用红线", "AGY专属技巧"], "preferences": ["通用偏好"], "view": "agy_only", "sync": True})
        req("/api/rules", "PUT", {"tips": ["通用红线", "Codex专属TOML"], "preferences": ["通用偏好"], "view": "codex_only", "sync": True})
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError) as error:
            req("/api/rules", "PUT", {"tips": [], "preferences": [], "view": "agy"})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()

        agy_doc = agy_target.read_text(encoding="utf-8")
        self.assertIn("@[trimemory_agy]", agy_doc)
        self.assertNotIn("AGY专属技巧", agy_doc)
        self.assertNotIn("Codex专属TOML", agy_doc)
        self.assertIn("AGY专属技巧", (self.home / "index/summary_agy.md").read_text(encoding="utf-8"))
        self.assertNotIn("Codex专属TOML", (self.home / "index/summary_agy.md").read_text(encoding="utf-8"))

        tree = req("/api/tree")
        self.assertEqual(tree["default_l0_view"], "agy")
        self.assertIn("AGY专属技巧", tree["l0"]["content"])
        self.assertNotIn("Codex专属TOML", tree["l0"]["content"])
        self.assertIn("Codex专属TOML", tree["l0_views"]["codex"]["content"])
        self.assertNotIn("AGY专属技巧", tree["l0_views"]["shared"]["content"])

        agy_rules = req("/api/rules?view=agy")
        self.assertEqual(agy_rules["shared_tips"], ["通用红线"])
        self.assertIn("AGY专属技巧", agy_rules["tips"])

        rec_c = req("/api/memories", "POST", {
            "title": "Codex 私有配置", "category": "note",
            "applicability": "codex_only", "raw_memory": "mcp__cua_repl 专属",
        })["record"]
        self.assertEqual(rec_c["applicability"], "codex_only")
        updated_c = req("/api/memories/" + rec_c["id"], "PUT", {"raw_memory": "mcp__cua_repl 更新"})["record"]
        self.assertEqual(updated_c["applicability"], "codex_only")

        for_agy = req("/api/memories?for_agent=agy")["memories"]
        self.assertEqual([m["id"] for m in for_agy], [])
        only_codex = req("/api/memories?applicability=codex_only")["memories"]
        self.assertEqual([m["id"] for m in only_codex], [rec_c["id"]])


if __name__ == "__main__":
    unittest.main()

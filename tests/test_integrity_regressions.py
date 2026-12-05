from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trimemory.cli import main
from trimemory.config import AppConfig, load_config, save_config
from trimemory.migration.codex_import import _snapshot_database
from trimemory.models import ConsolidationPatch, MemoryRecord
from trimemory.pipelines import run_consolidate, run_remember
from trimemory.pipelines.async_pipeline import _record_from_result
from trimemory.storage import StorageEngine
from trimemory.strategies import get_strategy
try:
    from tests._sandbox import IsolatedMemoryTestCase
except ImportError:
    from _sandbox import IsolatedMemoryTestCase
from trimemory.sync_targets import build_managed_block, infer_target_view, sync_instruction_targets


class IntegrityTests(IsolatedMemoryTestCase):
    TEMP_PREFIX = "trimemory-integrity-"

    def setUp(self):
        super().setUp()
        self.engine = StorageEngine(self.home)

    def record(self, rid, text, *, applicability="universal", category="tip", scope="global",
               workspace="", slug=None):
        field = "extracted_preferences" if category == "preference" else "extracted_tips"
        data = {"scope": scope, "rollout_summary": text, field: [text]}
        return MemoryRecord(id=rid, source_agent="manual", slug=slug or rid, category=category,
                            title=rid, summary=text, workspace=workspace, applicability=applicability,
                            raw_memory=json.dumps(data))

    def test_upgrade_existing_universal_column_default_without_reclassifying_rows(self):
        home = self.root / "old-database"
        db = home / "storage/memory.sqlite"
        db.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            conn.executescript("""
                CREATE TABLE memories (
                    id TEXT PRIMARY KEY, source_agent TEXT NOT NULL DEFAULT 'agy', slug TEXT NOT NULL,
                    category TEXT NOT NULL, title TEXT NOT NULL, workspace TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '[]', summary TEXT NOT NULL, raw_memory TEXT NOT NULL DEFAULT '',
                    source_file TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                    consolidated_at INTEGER, recall_count INTEGER NOT NULL DEFAULT 0, last_recalled_at INTEGER,
                    valid_from INTEGER NOT NULL, valid_to INTEGER, is_active INTEGER NOT NULL DEFAULT 1,
                    clean_status TEXT NOT NULL DEFAULT 'active', applicability TEXT NOT NULL DEFAULT 'universal'
                );
                CREATE INDEX memories_slug_test ON memories(slug);
                INSERT INTO memories(id,slug,category,title,summary,created_at,updated_at,valid_from)
                VALUES ('old','old','tip','old','previously classified',1,1,1);
                CREATE VIRTUAL TABLE memories_fts USING fts5(
                    id UNINDEXED, slug, title, tags, workspace, summary, raw_memory, tokenize='trigram'
                );
                INSERT INTO memories_fts(id,slug,title,tags,workspace,summary,raw_memory)
                SELECT id,slug,title,tags,workspace,summary,raw_memory FROM memories;
            """)
        engine = StorageEngine(home)
        self.assertEqual(engine.get_record("old").applicability, "universal")
        self.assertEqual([r.id for r in engine.search("previously")], ["old"])
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            default = next(row[4] for row in conn.execute("PRAGMA table_info(memories)") if row[1] == "applicability")
            self.assertEqual(default, "'unknown'")
            self.assertTrue(conn.execute("SELECT 1 FROM sqlite_master WHERE name='memories_slug_test'").fetchone())
            conn.execute("INSERT INTO memories(id,slug,category,title,summary,created_at,updated_at,valid_from) "
                         "VALUES('new','new','tip','new','newly inserted',1,1,1)")
            conn.commit()
        self.assertEqual(engine.get_record("new").applicability, "unknown")
        self.assertEqual([r.id for r in engine.search("newly")], ["new"])

    def test_canonical_views_seed_deduplicate_and_reject_writes_to_compiled(self):
        index = self.home / "index"
        (index / "memory_summary.md").write_text("## General Tips\n- shared\n\n## Other\nKeep me\n")
        (index / "summary_agy.md").write_text("## General Tips\n- shared\n- private\n")
        self.assertEqual(self.engine.get_rules("agy_only")["tips"], ["private"])
        self.engine.save_rules(tips=["shared"], preferences=["pref"], view="shared")
        self.assertEqual(self.engine.get_rules("agy")["specific_tips"], ["private"])
        self.assertTrue(self.engine.get_rules("agy")["readonly"])
        with self.assertRaisesRegex(ValueError, "compiled client view is read-only"):
            self.engine.save_rules(tips=[], preferences=[], view="agy")
        with self.assertRaisesRegex(ValueError, "compiled client view is read-only"):
            self.engine.save_rules(tips=[], preferences=[], view="codex")
        self.engine.save_rules(tips=["shared", "private", "private"], preferences=["pref"], view="agy_only")
        self.assertEqual(self.engine.get_rules("agy_only")["tips"], ["private"])
        self.engine.save_rules(tips=["shared", "private"], preferences=["pref"], view="shared")
        self.assertEqual(self.engine.get_rules("agy_only")["tips"], [])
        self.assertEqual(self.engine.get_rules("agy")["tips"], ["shared", "private"])
        self.assertIn("Keep me", self.engine.read_l0_summary("agy"))
        (index / "memory_summary.md").write_text("## General Tips\n- stale\n")
        self.engine.save_rules(tips=["updated"], preferences=[], view="default")
        self.assertIn("Keep me", self.engine.read_l0_summary("shared"))
        self.assertEqual((index / "memory_summary.md").read_bytes(), (index / "summary_shared.md").read_bytes())

    def test_empty_view_patches_preserve_overlays_and_back_up_all_sources(self):
        self.engine.save_rules(tips=["old shared"], preferences=[])
        self.engine.save_rules(tips=["agy private"], preferences=[], view="agy_only")
        self.engine.save_rules(tips=["codex private"], preferences=[], view="codex_only")
        self.engine.apply_consolidation_patch(ConsolidationPatch(
            updated_l0_summary="## General Tips\n- new shared\n", updated_l1_handbook="# Manual\n"),
            allow_shrink=True)
        self.assertEqual(self.engine.get_rules("agy")["tips"], ["new shared", "agy private"])
        self.assertEqual(self.engine.get_rules("codex")["tips"], ["new shared", "codex private"])
        backups = self.home / "index/.backups"
        for name in ("summary_shared.md", "summary_agy.md", "summary_codex.md",
                     "agy_only_rules.json", "codex_only_rules.json"):
            self.assertTrue(list(backups.glob(name + ".*.bak")), name)
        self.assertTrue(list(backups.glob("memory.*.bak.md")))
        self.engine.apply_consolidation_patch(ConsolidationPatch(
            updated_l0_summary=self.engine.read_l0_summary(), updated_l1_handbook="# Manual\n"),
            allowed_revoked_bullets={"agy private"})
        self.assertEqual(self.engine.get_rules("agy")["tips"], ["new shared"])
        self.assertEqual(self.engine.get_rules("codex")["tips"], ["new shared", "codex private"])

    def test_rescoping_removes_previously_protected_rule_from_shared_and_other_view(self):
        self.engine.save_rules(tips=["rule\n  detail"], preferences=[])
        self.engine.upsert_record(self.record("moved", "rule", applicability="codex_only"))
        class Provider:
            def generate_structured(self, **kwargs):
                return {"updated_l0_summary": "## General Tips\n- rule\n  detail\n",
                        "updated_l1_handbook": "", "tips_list": ["rule"], "preferences_list": [],
                        "changelog": ""}
        run_consolidate(memory_home=self.home, config=AppConfig(), provider_override=Provider(), sync_targets=False)
        self.assertEqual(self.engine.get_rules("shared")["tips"], [])
        self.assertEqual(self.engine.get_rules("agy")["tips"], [])
        self.assertTrue(any(item.startswith("rule") for item in self.engine.get_rules("codex")["tips"]))

    def test_unknown_and_project_cannot_promote_but_global_in_workspace_can(self):
        strategy = get_strategy("three_tier")
        raw = {"should_retain": True, "title": "t", "slug": "t", "category": "tip",
               "rollout_summary": "project only", "scope": "project",
               "workspace": "", "extracted_tips": []}
        parsed = strategy.parse_stage1_result(raw, default_workspace="/project")
        project = _record_from_result(parsed, record_id="project", source_agent="codex", workspace="/project")
        global_result = strategy.parse_stage1_result({**raw, "scope": "global",
                  "rollout_summary": "global rule", "extracted_tips": ["global rule"]}, default_workspace="/project")
        self.assertEqual(global_result.workspace, "")
        self.assertEqual(_record_from_result(global_result, record_id="global", source_agent="codex",
                                             workspace="/project").workspace, "")
        global_record = self.record("global-ws", "global rule", workspace="/project")
        unknown = self.record("legacy", "unreviewed rule", applicability="unknown")
        json_scalar = MemoryRecord(id="scalar", slug="scalar", title="scalar", category="tip",
                                   source_agent="manual", summary="json scalar rule", raw_memory='"scalar"')
        empty_global = self.record("empty-global", "not an extracted rule")
        empty_global.raw_memory = json.dumps({"scope": "global", "rollout_summary": empty_global.summary,
                                              "extracted_tips": [], "extracted_preferences": []})
        class Provider:
            def generate_structured(self, **kwargs):
                return {"updated_l0_summary": "## General Tips\n- project only\n- unreviewed rule\n- json scalar rule\n- not an extracted rule\n",
                        "updated_l1_handbook": "", "tips_list": ["project only", "unreviewed rule", "json scalar rule", "not an extracted rule"],
                        "preferences_list": [], "changelog": ""}
        result = strategy.run_consolidation(provider=Provider(), dirty_records=[project, unknown, global_record, json_scalar, empty_global],
                                            current_l0_summary="", current_l1_handbook="")
        for view in (result.updated_l0_summary, result.updated_l0_agy, result.updated_l0_codex):
            self.assertNotIn("project only", view)
            self.assertNotIn("unreviewed rule", view)
            self.assertNotIn("json scalar rule", view)
            self.assertNotIn("not an extracted rule", view)
            self.assertIn("global rule", view)

    def test_allow_shrink_and_inactive_task_groups_are_not_resurrected(self):
        self.engine.save_rules(tips=["old", "keep"], preferences=[])
        self.engine.apply_consolidation_patch(ConsolidationPatch(
            updated_l0_summary=self.engine.read_l0_summary(),
            updated_l1_handbook="# Task Group: Old\n\nold data\n\n# Task Group: Keep\n\nkeep data\n"))
        class Provider:
            def generate_structured(self, **kwargs):
                return {"updated_l0_summary": "## General Tips\n- keep\n",
                        "updated_l1_handbook": "# Task Group: Keep\n\nkeep data\n",
                        "tips_list": [], "preferences_list": [], "changelog": ""}
        run_consolidate(memory_home=self.home, if_dirty=False, allow_shrink=True,
                        config=AppConfig(), provider_override=Provider(), sync_targets=False)
        self.assertEqual(self.engine.get_rules()["tips"], ["keep"])
        self.assertNotIn("# Task Group: Old", self.engine.read_l1_handbook())
        old_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "task_group:Old"))
        self.assertEqual(self.engine.get_record(old_id).is_active, 0)
        from trimemory.strategies.three_tier import _preserve_missing_groups
        old = '---\ntrimemory_task_groups: ' + json.dumps({old_id: {"is_active": 0}}) + '\n---\n\n# Task Group: Old\n\nold data\n'
        self.assertNotIn("# Task Group: Old", _preserve_missing_groups(old, "# Task Group: Keep\n\nkeep\n"))

    def test_same_slug_supersession_is_limited_to_applicability(self):
        self.engine.save_rules(tips=[], preferences=[])
        self.engine.save_rules(tips=["same private"], preferences=[], view="agy_only")
        self.engine.save_rules(tips=["same private"], preferences=[], view="codex_only")
        agy = self.engine.upsert_record(self.record("agy-id", "same private", applicability="agy_only", slug="same"))
        codex = self.engine.upsert_record(self.record("codex-id", "same private", applicability="codex_only", slug="same"))
        class Provider:
            def generate_structured(self, **kwargs):
                if kwargs["schema_name"] == "active_remember":
                    self.prompt = kwargs["user_prompt"]
                    return {"should_retain": True, "title": "new", "slug": "new", "category": "tip",
                            "scope": "global", "applicability": "agy_only", "rollout_summary": "new",
                            "extracted_tips": ["new"], "superseded_slugs": ["same"]}
                return {"updated_l0_summary": "## General Tips\n", "updated_l1_handbook": "",
                        "tips_list": [], "preferences_list": [], "changelog": ""}
        provider = Provider()
        run_remember(instruction="new", source_agent="agy", memory_home=self.home, config=AppConfig(),
                     sync_targets=False, stage1_provider_override=provider, stage2_provider_override=provider)
        self.assertEqual(self.engine.get_record(agy.id).is_active, 0)
        self.assertEqual(self.engine.get_record(codex.id).is_active, 1)
        self.assertNotIn("same private", self.engine.get_rules("agy")["tips"])
        self.assertIn("same private", self.engine.get_rules("codex")["tips"])
        self.assertIn('"id": "codex-id"', provider.prompt)
        self.assertIn('"applicability": "codex_only"', provider.prompt)
        self.assertEqual(self.engine.deactivate_by_slugs(["codex-id"], allowed_applicabilities=["agy_only"]), 0)
        self.assertEqual(self.engine.deactivate_by_slugs(["codex-id"], allowed_applicabilities=["codex_only"]), 1)

    def test_daily_supersession_limits_same_slug_by_applicability(self):
        self.engine.upsert_record(self.record("agy-id", "agy old", applicability="agy_only", slug="same"),
                                  mark_consolidated=True)
        self.engine.upsert_record(self.record("codex-id", "codex old", applicability="codex_only", slug="same"),
                                  mark_consolidated=True)
        pending = self.record("remember-new", "new", applicability="agy_only")
        data = json.loads(pending.raw_memory)
        data["superseded_slugs"] = ["same"]
        pending.raw_memory = json.dumps(data)
        self.engine.upsert_record(pending)
        class Provider:
            def generate_structured(self, **kwargs):
                return {"updated_l0_summary": "## General Tips\n", "updated_l1_handbook": "",
                        "tips_list": [], "preferences_list": [], "changelog": ""}
        run_consolidate(memory_home=self.home, config=AppConfig(), provider_override=Provider(), sync_targets=False)
        self.assertEqual(self.engine.get_record("agy-id").is_active, 0)
        self.assertEqual(self.engine.get_record("codex-id").is_active, 1)

    def test_hash_reindex_is_idempotent_and_detects_same_second_changes(self):
        item = self.engine.upsert_record(self.record("native", "native body"), mark_consolidated=True)
        path = self.home / item.source_file
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(item.source_sha256, digest)
        self.assertNotIn("source_sha256:", path.read_text())
        self.engine.reindex_from_markdown()
        self.assertEqual(self.engine.count_dirty_records(), 0)
        self.assertEqual(self.engine.get_record(item.id).consolidated_at, item.consolidated_at)
        stamp = path.stat().st_mtime
        path.write_text(path.read_text().replace("native body", "native edit"))
        os.utime(path, (stamp, stamp))
        self.engine.reindex_from_markdown()
        self.assertEqual(self.engine.count_dirty_records(), 1)
        self.assertEqual(self.engine.get_record(item.id).summary, "native edit")
        self.engine.archive_record(item.id)
        archived = self.engine.get_record(item.id)
        self.assertEqual(archived.source_sha256, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_legacy_header_and_backfilled_hash_stay_clean(self):
        from trimemory.storage.engine import _parse_markdown
        text = "thread_id: legacy\ncwd: /project\n\n# Title\n\nBody\n"
        meta, body = _parse_markdown(text)
        self.assertEqual(meta["cwd"], "/project")
        self.assertEqual(body, "# Title\n\nBody\n")
        path = self.home / "rollouts/legacy.md"
        path.write_text(text)
        item = MemoryRecord(id="legacy", source_agent="codex", slug="legacy", category="rollout",
                            title="database title", summary="database summary", workspace="/project",
                            source_file="rollouts/legacy.md", applicability="unknown")
        self.engine.upsert_record(item, write_markdown=False, mark_consolidated=True)
        upgraded = StorageEngine(self.home)
        self.assertEqual(upgraded.get_record("legacy").source_sha256, hashlib.sha256(path.read_bytes()).hexdigest())
        upgraded.reindex_from_markdown()
        self.assertEqual(upgraded.count_dirty_records(), 0)
        self.assertEqual(upgraded.get_record("legacy").summary, "database summary")

    def test_snapshot_retries_immutable_only_without_wal(self):
        source, dest = self.root / "closed.sqlite", self.root / "snapshot.sqlite"
        with contextlib.closing(sqlite3.connect(str(source))) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE item(value)")
            conn.execute("INSERT INTO item VALUES (42)")
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        Path(str(source) + "-wal").unlink(missing_ok=True)
        Path(str(source) + "-shm").unlink(missing_ok=True)
        original = sqlite3.connect
        calls = []
        def connect(path, *args, **kwargs):
            calls.append(str(path))
            if str(path).startswith("file:") and "immutable=1" not in str(path):
                raise sqlite3.OperationalError("read-only WAL header")
            return original(path, *args, **kwargs)
        with patch("trimemory.migration.codex_import.sqlite3.connect", side_effect=connect):
            _snapshot_database(source, dest)
        self.assertTrue(any("immutable=1" in call for call in calls))
        with contextlib.closing(original(str(dest))) as conn:
            self.assertEqual(conn.execute("SELECT value FROM item").fetchone()[0], 42)

    def test_online_backup_contains_uncheckpointed_wal_and_compatibility_links(self):
        self.engine.upsert_record(self.record("memory", "backup"))
        (self.home / "sync/logs/test.log").write_text("omit")
        writer = sqlite3.connect(str(self.engine.db_path))
        self.addCleanup(writer.close)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE backup_probe(value)")
        writer.execute("INSERT INTO backup_probe VALUES ('committed')")
        writer.commit()
        self.assertTrue(Path(str(self.engine.db_path) + "-wal").exists())
        destination = self.root / "backup"
        manifest = self.engine.create_backup(destination)
        self.assertEqual(manifest["integrity_check"], "ok")
        self.assertTrue((destination / "MEMORY.md").is_symlink())
        self.assertTrue((destination / "index/rollout_summaries").is_symlink())
        self.assertFalse((destination / "sync/logs").exists())
        self.assertFalse(list((destination / "sync").glob("*.lock")))
        with contextlib.closing(sqlite3.connect(str(destination / "storage/memory.sqlite"))) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(conn.execute("SELECT value FROM backup_probe").fetchone()[0], "committed")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["backup", "--dest", str(self.root / "cli-backup")]), 0)
        self.assertEqual(json.loads(output.getvalue())["integrity_check"], "ok")

    def test_target_view_precedence_and_managed_examples(self):
        target = self.root / "antigravity-project/.codex/AGENTS.md"
        self.assertEqual(infer_target_view(target), "codex")
        self.assertEqual(infer_target_view(target, {str(target): "agy"}), "agy")
        cfg = AppConfig(target_views={str(target): "agy"})
        save_config(cfg, self.home)
        self.assertEqual(load_config(self.home).target_views, cfg.target_views)
        target.parent.mkdir(parents=True)
        sync_instruction_targets(l0_summary="shared", l0_by_view={"shared": "shared", "agy": "agy", "codex": "codex"},
                                 targets=[str(target)], memory_home=self.home)
        text = target.read_text()
        self.assertIn("agy", text)
        self.assertIn("--for-agent agy", text)
        self.assertIn("excludes `codex_only` records", text)
        self.assertIn("unfiltered", text)
        self.assertIn("--for-agent codex", build_managed_block("", self.home, for_agent="codex"))
        tilde_target = "~/custom/AGENTS.md"
        (self.root / "custom").mkdir()
        sync_instruction_targets(l0_summary="shared", l0_by_view={"shared": "shared", "codex": "codex"},
                                 targets=[tilde_target], memory_home=self.home, target_views={tilde_target: "codex"})
        self.assertIn("--for-agent codex", (self.root / "custom/AGENTS.md").read_text())

    def test_duplicate_thread_id_rollout_files_do_not_ping_pong_dirty_on_reindex(self):
        v2_file = self.home / "rollouts/2026-11-01-a-v2-slug.md"
        v1_file = self.home / "rollouts/2026-11-01-b-v1-slug.md"
        v2_file.write_text("thread_id: dup-tid\n\n# V2 Title\n\nV2 summary\n", encoding="utf-8")
        v1_file.write_text("thread_id: dup-tid\n\n# V1 Title\n\nV1 older summary\n", encoding="utf-8")
        rec = MemoryRecord(
            id="dup-tid", source_agent="codex", slug="v2-slug", category="rollout",
            title="V2 Title", summary="V2 summary", source_file="rollouts/2026-11-01-a-v2-slug.md",
            applicability="unknown", source_sha256=hashlib.sha256(v2_file.read_bytes()).hexdigest(),
        )
        self.engine.upsert_record(rec, write_markdown=False, mark_consolidated=True)
        for _ in range(2):
            self.engine.reindex_from_markdown()
            self.assertEqual(self.engine.count_dirty_records(), 0)
            loaded = self.engine.get_record("dup-tid")
            self.assertEqual(loaded.source_file, "rollouts/2026-11-01-a-v2-slug.md")
            self.assertEqual(loaded.summary, "V2 summary")

    def test_restore_backup_recovers_state_without_replacing_lock_inodes(self):
        rec = self.engine.upsert_record(self.record("keep-me", "initial rule"), mark_consolidated=True)
        self.engine.save_rules(tips=["initial rule"], preferences=[])
        (self.home / "sync/logs/keep.log").write_text("keep log\n", encoding="utf-8")
        lock_file = self.home / "sync/consolidate.lock"
        lock_file.touch()
        lock_inode_before = lock_file.stat().st_ino

        bkp = self.root / "full-backup"
        self.engine.create_backup(bkp)

        # Mutate live store after backup
        self.engine.delete_record(rec.id)
        self.engine.save_rules(tips=["mutated rule"], preferences=[])
        self.assertIsNone(self.engine.get_record(rec.id))

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["restore", "--from", str(bkp)]), 0)
        res = json.loads(output.getvalue())
        self.assertTrue(Path(res["pre_restore_backup"]).is_dir())
        self.assertEqual(lock_file.stat().st_ino, lock_inode_before)
        self.assertEqual((self.home / "sync/logs/keep.log").read_text(encoding="utf-8"), "keep log\n")
        self.assertIsNotNone(self.engine.get_record(rec.id))
        self.assertEqual(self.engine.get_rules("shared")["tips"], ["initial rule"])

    def test_ui_preserves_unknown_applicability_and_honors_config_target_views(self):
        import threading
        import urllib.request
        from trimemory.ui.server import create_ui_server

        custom_target = self.root / "custom-dir/AGENTS.md"
        custom_target.parent.mkdir(parents=True, exist_ok=True)
        cfg = AppConfig(instruction_targets=[str(custom_target)], target_views={str(custom_target): "agy"})
        legacy = self.engine.upsert_record(MemoryRecord(
            id="legacy-u", source_agent="codex", slug="legacy-u", category="note",
            title="Legacy Note", summary="old body", raw_memory="old body", applicability="unknown",
        ), mark_consolidated=True)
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

        updated = req(f"/api/memories/{legacy.id}", "PUT", {"raw_memory": "updated body"})["record"]
        self.assertEqual(updated["applicability"], "unknown")
        tree = req("/api/tree")
        self.assertEqual(tree["instruction_target_details"][0]["view"], "agy")
        req("/api/rules", "PUT", {"tips": ["only agy tip"], "preferences": [], "view": "agy_only", "sync": True})
        self.assertIn("@[trimemory_agy]", custom_target.read_text(encoding="utf-8"))
        self.assertIn("only agy tip", (self.home / "index/summary_agy.md").read_text(encoding="utf-8"))

    def test_agy_dynamic_include_fallbacks_and_idempotency(self):
        shared = (
            "## User Profile\n全栈研发与基础设施维护者，日常维护本地模型网关与自建节点。\n\n"
            "## General Tips\n- 通用红线A：永久禁止运行隔离测试 worker，仅允许单进程单文件执行测试。\n"
            "- 通用红线B：服务重启必须走原子命令，严禁拆分停止与启动。\n"
        )
        agy_view = shared + "- AGY专属规则B：浏览器自动化仅关闭自建标签页，严禁关闭主浏览器。\n"
        codex_view = shared + "- Codex专属规则C\n"
        self.engine.apply_consolidation_patch(ConsolidationPatch(
            updated_l0_summary=shared, updated_l1_handbook="",
            updated_l0_agy=agy_view, updated_l0_codex=codex_view,
        ))
        agy_target = self.root / ".gemini/config/AGENTS.md"
        codex_target = self.root / ".codex/AGENTS.md"
        agy_target.parent.mkdir(parents=True, exist_ok=True)
        codex_target.parent.mkdir(parents=True, exist_ok=True)
        static_prefix = "# User Defaults\n\n- Keep Chinese output.\n"
        agy_target.write_text(static_prefix, encoding="utf-8")

        res1 = sync_instruction_targets(
            l0_summary=self.engine.read_l0_summary(),
            l0_by_view=self.engine.read_l0_views(),
            targets=[str(agy_target), str(codex_target)],
            memory_home=self.home,
        )
        self.assertEqual(res1[0]["status"], "updated")
        self.assertFalse(res1[0]["compacted"])
        self.assertLess(res1[0]["bytes"], res1[0]["expanded_bytes"])
        self.assertLessEqual(res1[0]["expanded_bytes"], 23000)
        disk_text = agy_target.read_text(encoding="utf-8")
        self.assertTrue(disk_text.startswith(static_prefix + "\n"))
        self.assertIn(f"@[trimemory_agy]({self.home.resolve() / 'index/summary_agy.md'})", disk_text)
        self.assertNotIn("AGY专属规则B", disk_text)
        self.assertIn("Codex专属规则C", codex_target.read_text(encoding="utf-8"))
        self.assertNotIn("@[trimemory_agy]", codex_target.read_text(encoding="utf-8"))

        # Updating summary_agy.md within budget needs no disk rewrite on AGENTS.md
        self.engine.save_rules(
            tips=["AGY专属规则B：浏览器自动化仅关闭自建标签页，严禁关闭主浏览器。", "新增AGY规则D：邮箱读写统一后台静默操作。"],
            preferences=[],
            view="agy_only",
        )
        res2 = sync_instruction_targets(
            l0_summary=self.engine.read_l0_summary(),
            l0_by_view=self.engine.read_l0_views(),
            targets=[str(agy_target)],
            memory_home=self.home,
        )
        self.assertEqual(res2[0]["status"], "unchanged")
        self.assertGreater(res2[0]["expanded_bytes"], res1[0]["expanded_bytes"])

        # Mismatched ad-hoc summary must not emit @[trimemory_agy] pointing at stale disk content
        adhoc_target = self.root / ".gemini/adhoc_AGENTS.md"
        res_mismatch = sync_instruction_targets(
            l0_summary=shared,
            l0_by_view={"agy": "## General Tips\n- 未落盘临时规则\n"},
            targets=[str(adhoc_target)],
            memory_home=self.home,
        )
        self.assertEqual(res_mismatch[0]["status"], "updated")
        adhoc_text = adhoc_target.read_text(encoding="utf-8")
        self.assertNotIn("@[trimemory_agy]", adhoc_text)
        self.assertIn("未落盘临时规则", adhoc_text)

        # An oversized static prefix cannot hold a usable memory entry.
        oversized_target = self.root / ".gemini/oversized_AGENTS.md"
        big_prefix = "# Header\n" + ("Static rule line.\n" * 200)
        oversized_target.write_text(big_prefix, encoding="utf-8")
        res_over = sync_instruction_targets(
            l0_summary=self.engine.read_l0_summary(),
            l0_by_view=self.engine.read_l0_views(),
            targets=[str(oversized_target)],
            memory_home=self.home,
            max_target_file_bytes=len(big_prefix.encode("utf-8")) - 10,
        )
        self.assertEqual(res_over[0]["status"], "error")
        self.assertEqual(res_over[0]["error_code"], "insufficient_space")
        self.assertEqual(oversized_target.read_text(encoding="utf-8"), big_prefix)

    def test_consolidation_preserves_l1_l2_references_and_honors_superseded(self):
        old_l1 = (
            "# Task Group: Alpha 服务治理\n"
            "- [workspace: /repo/alpha]\n\n"
            "## 核心机制\n- 保持原子重启。\n\n"
            "## 关联 L2 档案\n"
            "- 运维手册：`runbooks/alpha-upgrade/SKILL.md`、`notes/old-superseded.md`\n"
            "- SQLite 复盘（用 `trimemory show \"<id-or-slug>\"` 读取）：`alpha-keep-slug` (`id-keep-1`)、`alpha-old-slug` (`id-sup-1`)\n\n"
            "# Task Group: Beta 搜索管线\n"
            "- [workspace: /repo/beta]\n\n"
            "## 融合规则\n- 源内先去重。\n\n"
            "## 关联 L2 档案\n"
            "- 笔记：`notes/beta-keep.md`\n"
            "- SQLite 复盘：`beta-db-keep`\n"
        )
        proposed_l1 = (
            "# Task Group: Alpha 服务治理\n"
            "- [workspace: /repo/alpha]\n\n"
            "## 核心机制\n- 保持原子重启与新健康检查。\n\n"
            "# Task Group: Beta 搜索管线\n"
            "- [workspace: /repo/beta]\n\n"
            "## 融合规则\n- 源内先去重。\n\n"
            "## 关联 L2 档案\n"
            "- 新增笔记：`notes/beta-new.md`\n"
        )

        class DropRefsProvider:
            def generate_structured(self, **_kwargs):
                return {
                    "updated_l0_summary": "## General Tips\n- 保持原子重启\n",
                    "updated_l0_agy": "## General Tips\n- 保持原子重启\n",
                    "updated_l0_codex": "## General Tips\n- 保持原子重启\n",
                    "updated_l1_handbook": proposed_l1,
                    "tips_list": ["保持原子重启"],
                    "preferences_list": [],
                    "changelog": "test l2 ref preservation",
                }

        superseded = [
            MemoryRecord(id="id-sup-1", source_agent="codex", slug="alpha-old-slug",
                         category="rollout", title="Old", summary="old"),
            MemoryRecord(id="id-sup-file", source_agent="codex", slug="old-superseded",
                         category="note", title="Old Note", summary="old", source_file="notes/old-superseded.md"),
        ]
        dirty = [self.record("new-beta", "beta detail", scope="project", workspace="/repo/beta", category="note")]
        strategy = get_strategy("three_tier")
        patch_res = strategy.run_consolidation(
            provider=DropRefsProvider(),
            dirty_records=dirty,
            current_l0_summary="## General Tips\n- 保持原子重启\n",
            current_l1_handbook=old_l1,
            superseded_records=superseded,
        )
        merged_l1 = patch_res.updated_l1_handbook
        self.assertIn("`runbooks/alpha-upgrade/SKILL.md`", merged_l1)
        self.assertIn("`alpha-keep-slug`", merged_l1)
        self.assertIn("`id-keep-1`", merged_l1)
        self.assertNotIn("old-superseded.md", merged_l1)
        self.assertNotIn("alpha-old-slug", merged_l1)
        self.assertNotIn("id-sup-1", merged_l1)
        self.assertIn("`notes/beta-new.md`", merged_l1)
        self.assertIn("`notes/beta-keep.md`", merged_l1)
        self.assertIn("`beta-db-keep`", merged_l1)

    def test_get_record_slug_prefers_active_and_newest(self):
        old_rec = MemoryRecord(
            id="rec-archived", source_agent="codex", slug="shared-slug",
            category="rollout", title="Archived", summary="archived",
            is_active=0, clean_status="archived", updated_at=200,
        )
        active_rec = MemoryRecord(
            id="rec-active", source_agent="codex", slug="shared-slug",
            category="rollout", title="Active", summary="active",
            is_active=1, clean_status="active", updated_at=100,
        )
        self.engine.upsert_record(old_rec, mark_consolidated=True)
        self.engine.upsert_record(active_rec, mark_consolidated=True)
        self.assertEqual(self.engine.get_record("shared-slug").id, "rec-active")
        self.assertEqual(self.engine.get_record("rec-archived").id, "rec-archived")

    def test_cli_search_compact_by_default_and_managed_block_uses_portable_grep(self):
        self.engine.upsert_record(MemoryRecord(
            id="apple-case", source_agent="codex", slug="apple-case-slug",
            category="rollout", title="Apple Case Followup",
            summary="Long summary " * 80, raw_memory="Long raw memory " * 120,
            applicability="universal",
        ), mark_consolidated=True)
        buf_compact = io.StringIO()
        with contextlib.redirect_stdout(buf_compact):
            self.assertEqual(main(["search", "Apple", "--for-agent", "agy"]), 0)
        compact_hit = json.loads(buf_compact.getvalue())["memories"][0]
        self.assertEqual(compact_hit["id"], "apple-case")
        self.assertIn("matched_snippet", compact_hit)
        self.assertNotIn("raw_memory", compact_hit)
        self.assertNotIn("summary", compact_hit)

        buf_full = io.StringIO()
        with contextlib.redirect_stdout(buf_full):
            self.assertEqual(main(["search", "Apple", "--for-agent", "agy", "--full"]), 0)
        full_hit = json.loads(buf_full.getvalue())["memories"][0]
        self.assertIn("raw_memory", full_hit)
        self.assertIn("summary", full_hit)

        block = build_managed_block("## General Tips\n- x\n", self.home, for_agent="agy")
        self.assertIn('grep -n "^# Task Group:"', block)
        self.assertIn("grep -rn -i", block)
        self.assertIn("~/.local/bin/trimemory search", block)
        self.assertNotIn("rg -n", block)

    def test_cli_ui_detach_reuse_and_stop(self):
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        def _quiet_stop():
            with contextlib.redirect_stdout(io.StringIO()):
                main(["--home", str(self.home), "ui", "--stop"])

        self.addCleanup(_quiet_stop)
        buf1 = io.StringIO()
        with contextlib.redirect_stdout(buf1):
            self.assertEqual(main(["--home", str(self.home), "ui", "--port", str(port), "--detach", "--no-open"]), 0)
        res1 = json.loads(buf1.getvalue())
        self.assertEqual(res1["status"], "started")
        self.assertEqual(res1["port"], port)

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            self.assertEqual(main(["--home", str(self.home), "ui", "--port", str(port), "--detach", "--no-open"]), 0)
        res2 = json.loads(buf2.getvalue())
        self.assertEqual(res2["status"], "already_running")

        buf3 = io.StringIO()
        with contextlib.redirect_stdout(buf3):
            self.assertEqual(main(["--home", str(self.home), "ui", "--stop"]), 0)
        res3 = json.loads(buf3.getvalue())
        self.assertEqual(res3["status"], "stopped")

    def test_run_remember_fast_global_preference_skips_stage2_llm(self):
        self.engine.apply_consolidation_patch(ConsolidationPatch(
            updated_l0_summary="## User preferences\n- 既有偏好\n\n## General Tips\n- 既有红线\n",
            updated_l1_handbook="# Task Group: Demo\n\n## 关联 L2 档案\n- 笔记：`notes/a.md`\n",
        ))

        class Stage1OnlyProvider:
            def generate_structured(self, **_kwargs):
                return {
                    "should_retain": True,
                    "category": "preference",
                    "title": "AI 代理执行命令偏好",
                    "slug": "ai-exec-cli-pref",
                    "tags": ["cli"],
                    "workspace": "",
                    "applicability": "universal",
                    "scope": "global",
                    "rollout_summary": "默认由 AI 直接执行命令行。",
                    "extracted_tips": [],
                    "extracted_preferences": ["默认由 AI 直接代理执行命令行操作，仅在必须人工授权时才让用户手敲。"],
                    "superseded_slugs": [],
                    "revoked_rules": [],
                }

        with patch("trimemory.providers.create_provider", side_effect=AssertionError("Stage-2 LLM should not be called")):
            res = run_remember(
                instruction="默认由 AI 直接代理执行命令行",
                source_agent="agy",
                category="preference",
                memory_home=self.home,
                config=AppConfig(instruction_targets=[]),
                stage1_provider_override=Stage1OnlyProvider(),
            )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(self.engine.count_dirty_records(), 0)
        self.assertIn("默认由 AI 直接代理执行命令行操作", self.engine.read_l0_summary("shared"))
        self.assertIn("默认由 AI 直接代理执行命令行操作", self.engine.read_l0_summary("agy"))
        self.assertIn("`notes/a.md`", self.engine.read_l1_handbook())


if __name__ == "__main__":
    unittest.main()

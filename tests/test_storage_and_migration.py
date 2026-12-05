from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from tests._sandbox import IsolatedMemoryTestCase
except ImportError:
    from _sandbox import IsolatedMemoryTestCase
from trimemory.migration import migrate_from_codex
from trimemory.models import ConservationError, ConsolidationPatch, MemoryRecord, SafetyGateError
from trimemory.storage import StateManager, StorageEngine, has_nomem_marker, section_bullets


class SandboxTest(IsolatedMemoryTestCase):
    TEMP_PREFIX = "trimemory-test-"

    def make_record(self, rid: str, **changes: object) -> MemoryRecord:
        values = {"id": rid, "source_agent": "codex", "slug": rid, "category": "note",
                  "title": rid, "summary": "A memory", "created_at": 100, "updated_at": 100,
                  "valid_from": 100}
        values.update(changes)
        return MemoryRecord(**values)


class StorageTests(SandboxTest):
    def setUp(self) -> None:
        super().setUp()
        self.engine = StorageEngine()

    def test_layout_does_not_seed_and_links_are_relative(self) -> None:
        self.assertFalse((self.home / "index/memory_summary.md").exists())
        self.assertEqual(os.readlink(self.home / "rollout_summaries"), "rollouts")
        self.engine.ensure_seed_files()
        before = (self.home / "index/memory_summary.md").read_text()
        self.engine.ensure_seed_files()
        self.assertEqual((self.home / "index/memory_summary.md").read_text(), before)
        self.assertTrue((self.home / "MEMORY.md").is_file())

    def test_short_tokens_trigram_mixed_and_like_escaping(self) -> None:
        self.engine.upsert_record(self.make_record("a", title="网络代理与 C++", summary="网络 代理 tracing Bun 77GB 100%"))
        self.engine.upsert_record(self.make_record("b", title="网络服务", summary="网络 unrelated"))
        for query in ("网络 代理", "C++", "tracing", "网络 tracing", "100%", "77GB"):
            with self.subTest(query=query):
                self.assertEqual([r.id for r in self.engine.search(query)], ["a"])
        self.assertEqual(self.engine.search("不存在"), [])
        self.assertEqual(self.engine.search("100_"), [])

    def test_workspace_affinity_before_limit_and_path_boundaries(self) -> None:
        for rid, workspace in (("sibling", "/tmp/project-other"), ("exact", "/tmp/project"),
                               ("child", "/tmp/project/sub"), ("parent", "/tmp")):
            self.engine.upsert_record(self.make_record(rid, title="shared-token 代理", summary="shared-token",
                                                       workspace=workspace, updated_at=200 if rid == "sibling" else 100))
        result = self.engine.search("shared-token", workspace="/tmp/project", limit=4)
        self.assertEqual(result[-1].id, "sibling")
        self.assertEqual({r.id for r in result[:3]}, {"exact", "child", "parent"})
        self.assertNotEqual(self.engine.search("shared-token", workspace="/tmp/project", limit=1)[0].id, "sibling")
        short = self.engine.search("代理", workspace="/tmp/project", limit=4)
        self.assertEqual(short[-1].id, "sibling")
        self.assertAlmostEqual(short[0].score / short[-1].score, 1.5, places=5)

    def test_raw_memory_snippet_and_recall(self) -> None:
        raw = "prefix " * 60 + "禁止 Bun isolated workers 使用 77GB 内存" + " suffix" * 60
        self.engine.upsert_record(self.make_record("raw", summary="系统性能记录", raw_memory=raw))
        record = self.engine.search("77GB")[0]
        self.assertIn("77GB", record.matched_snippet)
        self.assertIn("Bun", record.matched_snippet)
        self.assertLessEqual(len(record.matched_snippet), 202)
        self.assertEqual(self.engine.get_record("raw", bump_recall=True).recall_count, 1)

    def test_upsert_reuses_path_moves_category_and_fts_status(self) -> None:
        original = self.engine.upsert_record(self.make_record("same", category="rollout", title="original"))
        old = self.home / original.source_file
        self.assertTrue(old.is_file())
        changed = self.engine.upsert_record(self.make_record("same", category="rollout", title="updated", updated_at=101))
        self.assertEqual(changed.source_file, original.source_file)
        self.assertEqual(len(list((self.home / "rollouts").glob("*.md"))), 1)
        self.assertEqual(len(self.engine.search("updated")), 1)
        self.assertEqual(self.engine.search("original"), [])
        moved = self.engine.upsert_record(self.make_record("same", category="note", title="moved", updated_at=102))
        self.assertFalse(old.exists())
        self.assertTrue((self.home / moved.source_file).is_file())
        self.engine.archive_record("same")
        self.assertEqual(self.engine.search("moved"), [])
        self.assertEqual(len(self.engine.search("moved", include_inactive=True)), 1)
        self.assertIn('clean_status: "archived"', (self.home / moved.source_file).read_text())
        revived = self.engine.archive_record("same", active=True)
        self.assertIsNone(revived.valid_to)
        self.assertEqual(len(self.engine.search("moved")), 1)
        self.assertTrue(self.engine.delete_record("same"))
        self.assertFalse((self.home / moved.source_file).exists())
        self.assertEqual(self.engine.stats()["fts_count"], 0)

    def test_deactivate_reactivate_clears_valid_to(self) -> None:
        self.engine.upsert_record(self.make_record("old", slug="old-slug"))
        self.assertEqual(self.engine.deactivate_by_slugs(["old-slug"], valid_to=123), 1)
        self.assertEqual(self.engine.get_record("old").valid_to, 123)
        record = self.engine.get_record("old")
        record.is_active, record.clean_status = 1, "active"
        self.engine.upsert_record(record)
        self.assertIsNone(self.engine.get_record("old").valid_to)

    def test_upsert_database_error_restores_previous_markdown(self) -> None:
        record = self.engine.upsert_record(self.make_record("rollback", title="before"))
        path = self.home / record.source_file
        before = path.read_bytes()
        record.title = "after"
        record.source_agent = None
        with self.assertRaises(sqlite3.IntegrityError):
            self.engine.upsert_record(record)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.engine.get_record("rollback").title, "before")

    def test_runbook_update_delete_preserves_helpers_and_rejects_symlinks(self) -> None:
        record = self.engine.upsert_record(self.make_record("rb", slug="demo", category="runbook", summary="first"))
        skill = self.home / record.source_file
        self.assertEqual(skill.relative_to(self.home).as_posix(), "runbooks/demo/SKILL.md")
        helper = skill.parent / "scripts/helper.py"
        helper.parent.mkdir()
        helper.write_text("helper remains", encoding="utf-8")
        record.slug, record.summary = "renamed", "updated"
        saved = self.engine.upsert_record(record)
        self.assertEqual(saved.source_file, record.source_file)
        self.assertIn("updated", skill.read_text(encoding="utf-8"))
        self.assertTrue(self.engine.delete_record(record.id))
        self.assertFalse(skill.exists())
        self.assertEqual(helper.read_text(encoding="utf-8"), "helper remains")
        empty = self.engine.upsert_record(self.make_record("empty", slug="..", category="runbook"))
        empty_dir = (self.home / empty.source_file).parent
        self.assertNotIn(empty_dir.name, ("", ".", ".."))
        self.engine.delete_record(empty.id)
        self.assertFalse(empty_dir.exists())
        outside = self.root / "outside"
        outside.mkdir()
        (self.home / "runbooks/escape").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.engine.upsert_record(self.make_record("escape", slug="escape", category="runbook"))
        self.assertFalse((outside / "SKILL.md").exists())

    def test_same_second_edit_is_dirty_and_reindex_preserves_consolidation(self) -> None:
        with patch("trimemory.storage.engine.time.time", return_value=1234567890):
            saved = self.engine.upsert_record(self.make_record("same-second"), mark_consolidated=True)
            self.assertEqual(saved.consolidated_at, saved.updated_at)
            after_write = self.engine.upsert_record(self.make_record("after-write"))
            self.engine.mark_consolidated([after_write.id], timestamp=after_write.updated_at)
            self.engine.reindex_from_markdown()
            self.assertEqual(self.engine.count_dirty_records(), 0)
            self.assertEqual(self.engine.get_record(after_write.id).consolidated_at, after_write.updated_at)
            record = self.engine.get_record(saved.id)
            record.summary = "changed in same second"
            record.updated_at = record.consolidated_at
            edited = self.engine.upsert_record(record)
            self.assertIsNone(edited.consolidated_at)
            self.assertEqual(self.engine.count_dirty_records(), 1)

    def test_consolidation_rejects_equal_count_rule_replacement(self) -> None:
        self.engine.save_rules(tips=["Tip One", "Tip Two"], preferences=["Preference"])
        replacement = ConsolidationPatch(updated_l0_summary="## General Tips\n- Tip One\n- Other tip\n\n## User preferences\n- Preference\n",
                                         updated_l1_handbook="", tips_list=["Tip One", "Other tip"], preferences_list=["Preference"])
        with self.assertRaises(SafetyGateError):
            self.engine.apply_consolidation_patch(replacement)
        self.engine.apply_consolidation_patch(replacement, allowed_revoked_bullets={"  tip   two "})
        self.assertIn("Other tip", self.engine.read_l0_summary())

    def test_rule_editor_round_trip_preserves_full_blocks_and_lead(self) -> None:
        from trimemory.rules import section_rule_blocks
        text = ("## General Tips\n注意事项前言。\n- 同名规则\n  第一条说明\n  - 嵌套详情\n"
                "- 同名规则\n  第二条说明\n\n## User preferences\n偏好前言。\n- 中文\n  示例和原因\n")
        (self.home / "index/memory_summary.md").write_text(text, encoding="utf-8")
        expected = self.engine.get_rules()
        self.assertEqual(expected["tips"], ["同名规则\n  第一条说明\n  - 嵌套详情", "同名规则\n  第二条说明"])
        self.engine.save_rules(tips=expected["tips"], preferences=expected["preferences"])
        result = self.engine.read_l0_summary()
        self.assertIn("注意事项前言。", result)
        self.assertIn("偏好前言。", result)
        self.assertEqual(section_rule_blocks(result, "General Tips"), expected["tips"])
        self.assertEqual(self.engine.get_rules(), expected)
        self.assertEqual(json.loads((self.home / "index/general_tips.json").read_text()), expected["tips"])
        truncated = result.replace("  第一条说明\n  - 嵌套详情\n", "")
        with self.assertRaises(SafetyGateError):
            self.engine.apply_consolidation_patch(ConsolidationPatch(updated_l0_summary=truncated, updated_l1_handbook=""))

    def test_stage2_updates_task_group_index_and_preserves_archive_metadata(self) -> None:
        handbook = self.home / "knowledge_base/memory.md"
        handbook.write_text("# Task Group: keep\n\nold body\n\n# Task Group: removed\n\nobsolete\n", encoding="utf-8")
        self.engine.reindex_from_markdown()
        keep = self.engine.search("old body")[0]
        removed = self.engine.search("obsolete")[0]
        self.engine.archive_record(keep.id)
        result = self.engine.apply_consolidation_patch(ConsolidationPatch(
            updated_l0_summary="", updated_l1_handbook="# Task Group: keep\n\nnew body\n\n# Task Group: added\n\nfresh knowledge\n"))
        self.assertIn("trimemory_task_groups:", handbook.read_text(encoding="utf-8"))
        self.assertEqual(self.engine.get_record(keep.id).summary, "new body")
        self.assertFalse(self.engine.get_record(keep.id).is_active)
        self.assertFalse(self.engine.get_record(removed.id).is_active)
        self.assertEqual(self.engine.search("obsolete"), [])
        added = self.engine.search("fresh knowledge")[0]
        self.assertEqual(added.category, "task_group")
        self.assertIsNotNone(added.consolidated_at)
        self.assertEqual(result["processed"], 0)
        self.engine.apply_consolidation_patch(ConsolidationPatch(
            updated_l0_summary="", updated_l1_handbook="# Task Group: removed\n\nrestored topic\n"))
        self.assertTrue(self.engine.get_record(removed.id).is_active)
        self.assertEqual(self.engine.search("restored topic")[0].id, removed.id)

    def test_reindex_detects_manual_body_edit_and_keeps_unchanged_clean(self) -> None:
        edited = self.engine.upsert_record(self.make_record("edit"), mark_consolidated=True)
        untouched = self.engine.upsert_record(self.make_record("untouched"), mark_consolidated=True)
        path = self.home / edited.source_file
        path.write_text(path.read_text(encoding="utf-8").replace("A memory", "Changed externally"), encoding="utf-8")
        self.engine.reindex_from_markdown()
        changed = self.engine.get_record(edited.id)
        self.assertEqual(changed.summary, "Changed externally")
        self.assertIsNone(changed.consolidated_at)
        self.assertGreater(changed.updated_at, edited.updated_at)
        self.assertEqual(self.engine.get_record(untouched.id).consolidated_at, untouched.consolidated_at)

    def test_rule_save_failure_restores_all_files(self) -> None:
        self.engine.save_rules(tips=["original tip"], preferences=["original preference"])
        names = ("index/general_tips.json", "index/user_preferences.json", "index/memory_summary.md")
        before = {name: (self.home / name).read_bytes() for name in names}
        from trimemory.storage.engine import _atomic_text
        calls = []
        def fail_once(path: Path, text: str) -> None:
            calls.append(path)
            if len(calls) == 2:
                raise OSError("simulated write failure")
            _atomic_text(path, text)
        with patch("trimemory.storage.engine._atomic_text", side_effect=fail_once):
            with self.assertRaises(OSError):
                self.engine.save_rules(tips=["new tip"], preferences=["new preference"])
        self.assertEqual({name: (self.home / name).read_bytes() for name in names}, before)

    def test_safety_gate_backups_and_dirty_tracking(self) -> None:
        self.engine.save_rules(tips=["tip one", "tip two"], preferences=["pref one"])
        self.engine.upsert_record(self.make_record("pending"))
        old = self.engine.read_l0_summary()
        patch = ConsolidationPatch(updated_l0_summary="## General Tips\n- tip one\n\n## User preferences\n- pref one\n",
                                   updated_l1_handbook="# handbook", tips_list=["tip one"],
                                   preferences_list=["pref one"], processed_ids=["pending"])
        with self.assertRaises(SafetyGateError):
            self.engine.apply_consolidation_patch(patch)
        self.assertEqual(self.engine.read_l0_summary(), old)
        self.assertEqual(self.engine.count_dirty_records(), 1)
        patch.updated_l0_summary = old
        patch.tips_list = ["tip one", "tip two"]
        result = self.engine.apply_consolidation_patch(patch)
        self.assertEqual(result["processed_count"], 1)
        self.assertEqual(self.engine.count_dirty_records(), 0)
        self.assertEqual(len(list((self.home / "index/.backups").glob("*.bak.md"))), 2)
        self.assertEqual(self.engine.get_rules()["tips"], ["tip one", "tip two"])
        self.assertEqual(self.engine.read_l1_handbook(), "# handbook")
        patch.updated_l0_summary = "## General Tips\n- tip one\n\n## User preferences\n- pref one\n"
        self.engine.apply_consolidation_patch(patch, allow_shrink=True)
        self.assertEqual(len(section_bullets(self.engine.read_l0_summary(), "General Tips")), 1)

    def test_reindex_parses_managed_and_legacy_markdown(self) -> None:
        self.engine.ensure_seed_files()
        (self.home / "rollouts/legacy.md").write_text("thread_id: legacy-id\ncwd: /tmp/demo\n\n# Legacy title\n\nLegacy body azure.\n")
        (self.home / "notes/hand.md").write_text("---\nsource_agent: agy\ntags:\n  - red\n  - blue\n---\n# Handwritten\n\nManual redwood note.\n")
        skill = self.home / "runbooks/demo/SKILL.md"
        skill.parent.mkdir()
        skill.write_text("---\nname: demo\n---\n# Demo runbook\n\nUseful zebras.\n")
        (self.home / "knowledge_base/memory.md").write_text("# Task Group: Sample group\n\nExperience otters.\n")
        result = self.engine.reindex_from_markdown()
        self.assertEqual(result, {"rollout": 1, "note": 1, "runbook": 1, "task_group": 1, "missing_sources": []})
        self.assertEqual(self.engine.get_record("legacy-id").workspace, "/tmp/demo")
        self.assertEqual(self.engine.list_records(category="note")[0].tags, ["red", "blue"])
        self.assertEqual(self.engine.list_records(category="note")[0].source_agent, "agy")
        self.assertIsNotNone(self.engine.get_record("demo"))
        for word in ("azure", "redwood", "zebras", "otters"):
            self.assertEqual(len(self.engine.search(word)), 1)
        self.engine.reindex_from_markdown()
        self.assertEqual(sum(self.engine.stats()["category"].values()), 4)

    def test_archiving_legacy_file_preserves_body(self) -> None:
        path = self.home / "rollouts/legacy.md"
        original = "thread_id: abc\n\n# Legacy\n\nRetain every original byte.\n"
        path.write_text(original)
        self.engine.upsert_record(self.make_record("abc", category="rollout", source_file="rollouts/legacy.md"), write_markdown=False)
        self.engine.archive_record("abc")
        self.assertTrue(path.read_text().endswith(original))
        self.assertIn('clean_status: "archived"', path.read_text())

    def test_archiving_runbook_preserves_existing_metadata(self) -> None:
        skill = self.home / "runbooks/demo/SKILL.md"
        skill.parent.mkdir()
        skill.write_text("---\nname: demo\ndescription: Original description\n---\n# Demo\n\nKeep body.\n")
        self.engine.reindex_from_markdown()
        self.assertEqual(len(self.engine.search("Keep body")), 1)
        self.engine.archive_record("demo")
        text = skill.read_text()
        self.assertIn("name: demo\n", text)
        self.assertIn("description: Original description\n", text)
        self.assertIn('clean_status: "archived"', text)
        self.assertTrue(text.endswith("# Demo\n\nKeep body.\n"))
        self.engine.reindex_from_markdown()
        self.assertEqual(self.engine.search("Keep body"), [])

    def test_archiving_one_task_group_survives_reindex_without_affecting_others(self) -> None:
        handbook = self.home / "knowledge_base/memory.md"
        original = "# Task Group: first\n\nFirst otters.\n\n# Task Group: second\n\nSecond badgers.\n"
        handbook.write_text(original)
        self.engine.reindex_from_markdown()
        first = self.engine.search("otters")[0]
        self.engine.archive_record(first.id)
        self.assertTrue(handbook.read_text().endswith(original))
        self.engine.reindex_from_markdown()
        self.assertEqual(self.engine.search("otters"), [])
        self.assertEqual(len(self.engine.search("badgers")), 1)
        self.assertEqual(self.engine.get_record(first.id).clean_status, "archived")


class StateTests(SandboxTest):
    def test_nomem_excludes_code_urls_and_suffixes(self) -> None:
        for text in ("#nomem", "please #no-memory now", "(#NOMEMORY)", "#no-mem"):
            self.assertTrue(has_nomem_marker(text), text)
        for text in ("```text\n#nomem\n```", "~~~python\n#no-memory\n~~~", "inline `#nomem` code",
                     "double ``#nomem`` code", "https://example.com/#nomem", "[jump](#nomem)",
                     "<a href=\"#nomem\">jump</a>", "word#nomem", "#nomemory-more"):
            self.assertFalse(has_nomem_marker(text), text)
        self.assertTrue(has_nomem_marker("```\n#nomem\n```\nactual #no-mem"))

    def test_legacy_key_and_privacy_commit_race(self) -> None:
        state = StateManager()
        state.save({"conversations": {"abc": {"ignored": False, "last_extracted_mtime": 100}}})
        self.assertFalse(state.should_scan("agy:abc", 100, now=10000))
        self.assertTrue(state.should_scan("agy:abc", 101, now=10000))
        self.assertFalse(state.should_scan("agy:abc", 9000, now=10000))
        state.set_ignored("agy:abc", ignored=True, reason="privacy")
        self.assertEqual(state.can_commit_session("agy:abc")[0], False)
        self.assertEqual(state.mark_extracted("agy:abc", mtime=200, source_agent="agy", source_path="source"),
                         {"committed": False, "ignored": True})
        self.assertEqual(state.get_session_state("agy:abc")["last_extracted_mtime"], 100)
        state.set_ignored("agy:abc", ignored=False)
        allowed, unignored_at = state.can_commit_session("agy:abc")
        self.assertTrue(allowed)
        self.assertGreater(unignored_at, 0)
        result = state.mark_extracted("agy:abc", mtime=200, source_agent="agy", source_path="source")
        self.assertTrue(result["committed"])
        self.assertNotIn("agy:abc", state.load()["conversations"])
        state.mark_extracted("agy:abc", mtime=150, source_agent="agy", source_path="source")
        self.assertEqual(state.get_session_state("agy:abc")["last_extracted_mtime"], 200)
        state.mark_skipped("codex:hidden", mtime=400, reason="headless")
        self.assertEqual(len(state.list_sessions(ignored_only=True)), 0)
        self.assertEqual(state.get_session_state("codex:hidden")["skip_reason"], "headless")
        self.assertFalse(state.should_scan("codex:hidden", 400, now=10000))
        self.assertTrue(state.should_scan("codex:hidden", 401, now=10000))

    def test_lock_timeout_and_concurrent_updates(self) -> None:
        state = StateManager()
        entered, release = threading.Event(), threading.Event()
        def holder() -> None:
            with state.lock():
                entered.set()
                release.wait(5)
        thread = threading.Thread(target=holder)
        thread.start()
        self.assertTrue(entered.wait(2))
        try:
            with self.assertRaises(TimeoutError):
                with state.lock(timeout=0.05):
                    pass
        finally:
            release.set()
            thread.join(2)
        errors = []
        def update(i: int) -> None:
            try:
                state.set_ignored("codex:%d" % i, ignored=True)
            except Exception as error:
                errors.append(error)
        workers = [threading.Thread(target=update, args=(i,)) for i in range(12)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(len(state.list_sessions(ignored_only=True)), 12)

    def test_direct_state_save_and_engine_start_respect_migration_locks(self) -> None:
        state = StateManager()
        for lock_name, action in (("state", lambda: state.save({"conversations": {"new": {}}})),
                                  ("storage", lambda: StorageEngine(self.home))):
            started, done, errors = threading.Event(), threading.Event(), []
            def worker():
                started.set()
                try:
                    action()
                except Exception as exc:
                    errors.append(exc)
                finally:
                    done.set()
            with state.lock(lock_name):
                thread = threading.Thread(target=worker)
                thread.start()
                self.assertTrue(started.wait(2))
                self.assertFalse(done.wait(0.1))
            thread.join(5)
            self.assertTrue(done.is_set())
            self.assertEqual(errors, [])


_DB_SCHEMA = """CREATE TABLE stage1_outputs (
    thread_id TEXT PRIMARY KEY, source_updated_at INTEGER NOT NULL, raw_memory TEXT NOT NULL,
    rollout_summary TEXT NOT NULL, rollout_slug TEXT, generated_at INTEGER NOT NULL,
    usage_count INTEGER, last_usage INTEGER, selected_for_phase2 INTEGER NOT NULL DEFAULT 0,
    selected_for_phase2_source_updated_at INTEGER
)"""


def _write_fixture_db(path: Path, rows: list[tuple]) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path))
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute(_DB_SCHEMA)
    connection.executemany("INSERT INTO stage1_outputs VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    connection.commit()
    return connection


class MigrationTests(SandboxTest):
    def test_online_backup_with_concurrent_wal_writer(self) -> None:
        from trimemory.migration.codex_import import _snapshot_database
        source = self.root / "source & wal.sqlite"
        dest = self.root / "snapshot.sqlite"
        ready, stop = threading.Event(), threading.Event()
        failures = []
        def writer():
            connection = sqlite3.connect(str(source), timeout=5)
            try:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA wal_autocheckpoint=0")
                connection.execute("CREATE TABLE pairs (batch INTEGER, item INTEGER)")
                connection.executemany("INSERT INTO pairs VALUES (0, ?)", [(1,), (2,)])
                connection.commit()
                ready.set()
                for index in range(1, 200):
                    if stop.is_set():
                        break
                    connection.executemany("INSERT INTO pairs VALUES (?, ?)", [(index, 1), (index, 2)])
                    connection.commit()
                    stop.wait(0.001)
            except Exception as exc:
                failures.append(exc)
                ready.set()
            finally:
                connection.close()
        thread = threading.Thread(target=writer)
        thread.start()
        try:
            self.assertTrue(ready.wait(5))
            self.assertEqual(failures, [])
            self.assertTrue(Path(str(source) + "-wal").exists())
            _snapshot_database(source, dest)
        finally:
            stop.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        connection = sqlite3.connect(str(dest))
        try:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            pairs = connection.execute("SELECT batch, count(*) FROM pairs GROUP BY batch").fetchall()
            self.assertTrue(pairs)
            self.assertTrue(all(count == 2 for _, count in pairs))
        finally:
            connection.close()

    def make_source(self) -> tuple[Path, Path]:
        source = self.root / "codex-snapshot"
        source.mkdir()
        for name in ("memories", "memories_v2"):
            root = source / name
            (root / "rollout_summaries").mkdir(parents=True)
            (root / "extensions/ad_hoc/notes").mkdir(parents=True)
        v1, v2 = source / "memories", source / "memories_v2"
        (v1 / "memory_summary.md").write_text("v1\n\n## User preferences\n- pref 1\n\n## General Tips\n- tip 1\n\n## What's in Memory\nold index\n")
        (v2 / "memory_summary.md").write_text("v1\n\n## User preferences\n- pref 2\n\n## General Tips\n- tip 2\n\n## What's in Memory\nnew index\n")
        (v1 / "MEMORY.md").write_text("# Task Group: A\n\nFirst.\n\n# Task Group: B\n\nSecond.\n")
        (v1 / "raw_memories.md").write_text("Raw history")
        (v1 / "rollout_summaries/one.md").write_text("thread_id: a\ncwd: /tmp/project\n\n# one\nold body")
        (v2 / "rollout_summaries/one.md").write_text("thread_id: a\ncwd: /tmp/project\n\n# one\nnew body")
        (v2 / "rollout_summaries/two.md").write_text("thread_id: b\n\n# two\nbody")
        (v2 / "rollout_summaries/3-test_response.md").write_text("thread_id: d\n\n# test response\nnoise")
        (v1 / "extensions/ad_hoc/notes/note.md").write_text("# A note\nRemember this.")
        (v1 / "extensions/ad_hoc/notes/2026-W33-memory-governance.md").write_text("# log\nlog")
        (v2 / "extensions/ad_hoc/notes/compaction-test.md").write_text("# scratch\nexperiment")
        (v2 / "extensions/ad_hoc/notes/deleted-demo.md").write_text("source_client: Antigravity\n\n/scratch/demo/index.html 已删除")
        (v2 / "extensions/ad_hoc/notes/active-agy.md").write_text("source_client: Antigravity\n\nA useful lasting note.")
        for name in ("useful", "computer-use-reliability", "node-repl-browser-contract"):
            skill = v1 / "skills" / name
            (skill / "scripts").mkdir(parents=True)
            (skill / "SKILL.md").write_text("# " + name + "\nInstruction")
            (skill / "scripts/helper.txt").write_text("helper " + name)
        conn1 = _write_fixture_db(source / "memories_1.sqlite", [
            ("a", 100, "v1 complete raw", "# old summary", "old", 90, 3, 50, 0, None),
            ("c", 100, "Antigravity conversation: details", "# c", "c", 90, None, None, 0, None)])
        conn2 = _write_fixture_db(source / "memories_v2_1.sqlite", [
            ("a", 110, "", "# new summary", "new", 105, 4, 75, 0, None),
            ("b", 110, "v2 raw", "# b", "b", 105, 1, 60, 0, None),
            ("d", 110, "", "test response noise", "d", 105, 1, 60, 0, None)])
        self.addCleanup(conn1.close)
        self.addCleanup(conn2.close)
        legacy = self.root / "legacy.json"
        legacy.write_text(json.dumps({"conversations": {"a": {"ignored": True, "ignoredReason": "privacy",
                          "ignoredAt": 43, "lastExtractedAt": 42}}}))
        self.assertTrue(Path(str(source / "memories_1.sqlite") + "-wal").exists())
        return source, legacy

    def test_migration_preserves_distinct_multiline_rule_blocks(self) -> None:
        source, legacy = self.make_source()
        (source / "memories/memory_summary.md").write_text(
            "## User preferences\n- pref\n  detail one\n\n## General Tips\n- same\n  first\n", encoding="utf-8")
        (source / "memories_v2/memory_summary.md").write_text(
            "## User preferences\n- pref\n  detail two\n\n## General Tips\n- same\n  second\n", encoding="utf-8")
        report = migrate_from_codex(source_home=source, target_home=self.home, legacy_state_path=legacy)
        self.assertTrue(report["passed"])
        self.assertEqual(StorageEngine(self.home).get_rules()["tips"], ["same\n  first", "same\n  second"])
        self.assertEqual(StorageEngine(self.home).get_rules()["preferences"], ["pref\n  detail one", "pref\n  detail two"])

    def test_migration_detects_target_write_during_preparation(self) -> None:
        from trimemory.migration import codex_import
        source, legacy = self.make_source()
        original = codex_import._merge_summaries
        def concurrent_write(texts):
            result = original(texts)
            StorageEngine(self.home).upsert_record(self.make_record("concurrent", summary="keep this"))
            return result
        with patch.object(codex_import, "_merge_summaries", side_effect=concurrent_write):
            with self.assertRaisesRegex(ConservationError, "changed during migration"):
                migrate_from_codex(source_home=source, target_home=self.home, legacy_state_path=legacy, force_rebuild=True)
        self.assertEqual(StorageEngine(self.home).get_record("concurrent").summary, "keep this")

    def test_migrations_to_same_target_are_serialized(self) -> None:
        from trimemory.migration import codex_import
        source, legacy = self.make_source()
        original = codex_import._merge_summaries
        preparing, release = threading.Event(), threading.Event()
        lock_inodes = []
        outcomes = []
        def pause_first(texts):
            lock_inodes.append((self.home / "sync/consolidate.lock").stat().st_ino)
            preparing.set()
            if not release.wait(5):
                raise TimeoutError("test did not release migration")
            return original(texts)
        def migrate():
            try:
                outcomes.append(migrate_from_codex(source_home=source, target_home=self.home, legacy_state_path=legacy))
            except Exception as exc:
                outcomes.append(exc)
        with patch.object(codex_import, "_merge_summaries", side_effect=pause_first):
            first = threading.Thread(target=migrate)
            first.start()
            second = None
            try:
                self.assertTrue(preparing.wait(5))
                second = threading.Thread(target=migrate)
                second.start()
            finally:
                release.set()
                first.join(10)
                if second:
                    second.join(10)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(sum(isinstance(item, dict) and item.get("passed") for item in outcomes), 1)
        self.assertEqual(sum(isinstance(item, ConservationError) for item in outcomes), 1)
        self.assertEqual((self.home / "sync/consolidate.lock").stat().st_ino, lock_inodes[0])

    def test_lossless_wal_migration_and_rebuild_guard(self) -> None:
        source, legacy = self.make_source()
        report = migrate_from_codex(source_home=source, target_home=self.home, legacy_state_path=legacy)
        self.assertTrue(report["passed"])
        self.assertEqual(len(report["checks"]), 12)
        self.assertTrue(all(c["passed"] for c in report["checks"].values()))
        engine = StorageEngine(self.home)
        self.assertEqual(engine.get_record("a").raw_memory, "v1 complete raw")
        self.assertEqual(engine.get_record("a").summary, "# new summary")
        self.assertEqual(engine.get_record("a").last_recalled_at, 75)
        self.assertEqual(engine.get_record("c").source_agent, "agy")
        self.assertEqual(engine.count_dirty_records(), 0)
        engine.reindex_from_markdown()
        self.assertEqual(engine.count_dirty_records(), 0)
        self.assertEqual(engine.get_record("a").applicability, "unknown")
        self.assertTrue((self.home / "archive/duplicates/v1-one.md").exists())
        self.assertTrue((self.home / "archive/test_responses/3-test_response.md").exists())
        self.assertTrue((self.home / "archive/scratch/compaction-test.md").exists())
        self.assertTrue((self.home / "archive/scratch/deleted-demo.md").exists())
        self.assertEqual(engine.get_record("d").clean_status, "archived")
        self.assertEqual(engine.search("noise"), [])
        self.assertEqual(engine.list_records(category="note", source_agent="agy")[0].slug, "active-agy")
        self.assertTrue((self.home / "archive/retired_skills/computer-use-reliability/scripts/helper.txt").exists())
        self.assertFalse(StateManager(self.home).can_commit_session("agy:a")[0])
        with self.assertRaises(ConservationError):
            migrate_from_codex(source_home=source, target_home=self.home, legacy_state_path=legacy)
        rebuilt = migrate_from_codex(source_home=source, target_home=self.home, legacy_state_path=legacy, force_rebuild=True)
        self.assertTrue(Path(rebuilt["backup"]).exists())
        self.assertEqual(json.loads((self.home / "index/migration_report.json").read_text()), rebuilt)
        self.assertEqual(StorageEngine(self.home).get_record("a").raw_memory, "v1 complete raw")

    def test_unchanged_target_when_conservation_preparation_fails(self) -> None:
        source, legacy = self.make_source()
        self.home.mkdir()
        (self.home / "keep.txt").write_text("preserve")
        (source / "memories/MEMORY.md").unlink()
        with self.assertRaises(ConservationError):
            migrate_from_codex(source_home=source, target_home=self.home, legacy_state_path=legacy)
        self.assertEqual((self.home / "keep.txt").read_text(), "preserve")
        self.assertFalse((self.home / "storage/memory.sqlite").exists())

    def test_unknown_nonempty_target_database_requires_force(self) -> None:
        source, legacy = self.make_source()
        (self.home / "storage").mkdir(parents=True)
        connection = sqlite3.connect(str(self.home / "storage/memory.sqlite"))
        connection.execute("CREATE TABLE unrelated (value TEXT)")
        connection.execute("INSERT INTO unrelated VALUES ('preserve')")
        connection.commit()
        connection.close()
        with self.assertRaises(ConservationError):
            migrate_from_codex(source_home=source, target_home=self.home, legacy_state_path=legacy)
        connection = sqlite3.connect(str(self.home / "storage/memory.sqlite"))
        try:
            self.assertEqual(connection.execute("SELECT value FROM unrelated").fetchone()[0], "preserve")
        finally:
            connection.close()


class RealSnapshotTests(SandboxTest):
    def test_twelve_conservation_checks_on_prepared_snapshot(self) -> None:
        snapshot_var = os.environ.get("TRIMEMORY_CODEX_SNAPSHOT", "")
        if not snapshot_var:
            self.skipTest("set TRIMEMORY_CODEX_SNAPSHOT to a prepared temporary snapshot")
        snapshot = Path(snapshot_var).resolve()
        # Tests may only read a pre-prepared snapshot inside the OS temporary directory.
        self.assertEqual(os.path.commonpath([str(snapshot), str(Path(tempfile.gettempdir()).resolve())]),
                         str(Path(tempfile.gettempdir()).resolve()))
        source = snapshot / "codex"
        legacy = snapshot / "legacy-state.json"
        report = migrate_from_codex(source_home=source, target_home=self.home, legacy_state_path=legacy)
        self.assertEqual(len(report["checks"]), 12)
        self.assertTrue(all(value["passed"] for value in report["checks"].values()))
        engine = StorageEngine(self.home)
        self.assertEqual(engine.count_dirty_records(), 0)
        source_data = []
        for filename in ("memories_1.sqlite", "memories_v2_1.sqlite"):
            con = sqlite3.connect(str(source / filename))
            try:
                source_data.append({row[0]: row[1:] for row in con.execute(
                    "SELECT thread_id,raw_memory,rollout_summary,last_usage FROM stage1_outputs")})
            finally:
                con.close()
        records = {record.id: record for record in engine.list_records(category="rollout", status="all", limit=100000)}
        self.assertEqual(set(records), set(source_data[0]) | set(source_data[1]))
        for rid, record in records.items():
            v1, v2 = source_data[0].get(rid), source_data[1].get(rid)
            self.assertEqual(record.raw_memory, (v1[0] if v1 and v1[0] is not None else (v2[0] if v2 else "")) or "")
            self.assertEqual(record.summary, (v2[1] if v2 and v2[1] is not None else (v1[1] if v1 else "")) or "")
            values = [v[2] for v in (v1, v2) if v and v[2] is not None]
            self.assertEqual(record.last_recalled_at, max(values) if values else None)
        archived_tests = self.home / "archive/test_responses"
        for path in archived_tests.glob("*.md"):
            match = re.search(r"(?m)^thread_id:\s*(\S+)", path.read_text(encoding="utf-8"))
            if match and match.group(1) in records:
                self.assertEqual(records[match.group(1)].clean_status, "archived")
        print("\nSnapshot conservation:", json.dumps(report["counts"], ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import os
import plistlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

try:
    from tests._sandbox import IsolatedMemoryTestCase
except ImportError:
    from _sandbox import IsolatedMemoryTestCase
from trimemory.config import AppConfig
from trimemory.models import (CanonicalSession, CanonicalTurn, ConsolidationPatch,
                              MemoryRecord, ProviderError, Stage1ExtractionResult,
                              StrategyLLMRequest)

# Allow this suite to run before the concurrently developed modules are present.
# When they exist, all storage/state/strategy assertions exercise the real modules.
try:
    if os.environ.get("TRIMEMORY_TEST_FAKE_STORAGE") == "1":
        raise ImportError("requested fake storage")
    from trimemory.storage import StateManager, StorageEngine
    REAL_STORAGE = True
except ImportError:
    REAL_STORAGE = False
    module = types.ModuleType("trimemory.storage")

    class StorageEngine:
        databases = {}
        def __init__(self, memory_home=None):
            self.memory_home = Path(memory_home).resolve()
            self.memory_home.mkdir(parents=True, exist_ok=True)
            self.db = self.databases.setdefault(str(self.memory_home), {})
        def ensure_layout(self):
            pass
        def upsert_record(self, record, write_markdown=True, mark_consolidated=False, preserve_consolidated=False):
            record = copy.deepcopy(record)
            record.created_at = record.created_at or int(time.time())
            record.updated_at = record.updated_at or int(time.time())
            if mark_consolidated:
                record.consolidated_at = record.updated_at
            elif not preserve_consolidated:
                record.consolidated_at = None
            if write_markdown:
                path = self.memory_home / "notes" / (record.id.replace(":", "-") + ".md")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(record.summary, encoding="utf-8")
                record.source_file = str(path.relative_to(self.memory_home))
            self.db[record.id] = record
            return copy.deepcopy(record)
        def get_record(self, key, bump_recall=False):
            record = next((x for x in self.db.values() if x.id == key or x.slug == key), None)
            return copy.deepcopy(record)
        def delete_record(self, key):
            item = self.get_record(key)
            if not item:
                return False
            self.db.pop(item.id)
            if item.source_file:
                (self.memory_home / item.source_file).unlink(missing_ok=True)
            return True
        def deactivate_by_slugs(self, slugs, valid_to=None, reason="superseded", exclude_ids=None):
            count = 0
            for item in self.db.values():
                if item.slug in slugs and item.is_active and item.id not in (exclude_ids or []):
                    item.is_active, item.clean_status = 0, reason
                    count += 1
            return count
        def archive_record(self, key, active=False):
            item = self.get_record(key)
            if item:
                item.is_active, item.clean_status = int(active), "active" if active else "archived"
                self.db[item.id] = item
            return item
        def list_records(self, source_agent="", category="", workspace="", status="active", limit=100, offset=0):
            return [copy.deepcopy(x) for x in self.db.values() if
                    (status == "all" or (status == "active") == bool(x.is_active)) and
                    (not source_agent or x.source_agent == source_agent) and
                    (not category or x.category == category) and (not workspace or x.workspace == workspace)][offset:offset+limit]
        def search(self, query, source_agent="", category="", workspace="", include_inactive=False, limit=10):
            return [x for x in self.list_records(source_agent, category, workspace, "all" if include_inactive else "active")
                    if query.lower() in (x.title + x.summary + x.raw_memory).lower()][:limit]
        def get_dirty_records(self, max_chars=80000):
            return [x for x in self.list_records() if x.consolidated_at is None or x.updated_at > x.consolidated_at]
        def count_dirty_records(self):
            return len(self.get_dirty_records())
        def mark_consolidated(self, ids, timestamp=None):
            for key in ids:
                self.db[key].consolidated_at = timestamp or int(time.time())
            return len(ids)
        def read_l0_summary(self):
            path = self.memory_home / "index/memory_summary.md"
            return path.read_text(encoding="utf-8") if path.exists() else ""
        def read_l1_handbook(self):
            path = self.memory_home / "MEMORY.md"
            return path.read_text(encoding="utf-8") if path.exists() else ""
        def apply_consolidation_patch(self, result, allow_shrink=False, allowed_revoked_bullets=None):
            path = self.memory_home / "index/memory_summary.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(result.updated_l0_summary, encoding="utf-8")
            (self.memory_home / "MEMORY.md").write_text(result.updated_l1_handbook, encoding="utf-8")
            self.mark_consolidated(result.processed_ids)
            return {"processed": len(result.processed_ids)}
        def get_rules(self):
            return getattr(self, "rules", {"tips": [], "preferences": []})
        def save_rules(self, tips, preferences):
            self.rules = {"tips": tips, "preferences": preferences}
            path = self.memory_home / "index/memory_summary.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("## General Tips\n" + "\n".join("- " + x for x in tips) +
                            "\n## User preferences\n" + "\n".join("- " + x for x in preferences), encoding="utf-8")
            return self.rules
        def stats(self):
            return {"active_count": len(self.list_records()), "dirty_count": self.count_dirty_records()}
        def reindex_from_markdown(self):
            return {"count": len(self.db)}

    class StateManager:
        databases = {}
        def __init__(self, memory_home=None):
            self.db = self.databases.setdefault(str(Path(memory_home).resolve()), {})
        @contextlib.contextmanager
        def lock(self, name="state", timeout=5.0):
            yield
        def should_scan(self, key, mtime, idle_seconds=7200, now=None):
            entry = self.db.get(key, {})
            return not entry.get("ignored") and mtime > entry.get("last_extracted_mtime", 0) and (now or time.time()) - mtime >= idle_seconds
        def can_commit_session(self, key):
            entry = self.db.get(key, {})
            return not entry.get("ignored"), entry.get("unignored_at", 0)
        def get_session_state(self, key):
            return self.db.get(key)
        def mark_skipped(self, key, mtime, reason, source_agent="", source_path=""):
            self.db.setdefault(key, {}).update(skip_reason=reason, last_extracted_mtime=mtime,
                                               source_agent=source_agent, source_path=source_path)
        def mark_extracted(self, key, mtime, source_agent, source_path, **kwargs):
            kwargs.pop("_state_locked", None)
            if self.db.get(key, {}).get("ignored"):
                return {"committed": False, "ignored": True}
            self.db.setdefault(key, {}).update(last_extracted_mtime=mtime, source_agent=source_agent, source_path=source_path, **kwargs)
            return {"committed": True}
        def set_ignored(self, key, ignored, reason="cli", source_agent="", source_path="", workspace="", _state_locked=False):
            entry = self.db.setdefault(key, {})
            entry.update(ignored=ignored, ignore_reason=reason, source_agent=source_agent, source_path=source_path, workspace=workspace)
            if not ignored:
                entry["unignored_at"] = time.time()
            return entry.copy()
        def list_sessions(self, ignored_only=False):
            return [{**value, "session_key": key} for key, value in self.db.items() if not ignored_only or value.get("ignored")]

    module.StorageEngine, module.StateManager = StorageEngine, StateManager
    sys.modules["trimemory.storage"] = module
    setattr(sys.modules["trimemory"], "storage", module)

try:
    import trimemory.adapters
except ImportError:
    module = types.ModuleType("trimemory.adapters")
    module.get_adapter = lambda name, config: None
    module.render_turns_with_budget = lambda turns, budget=50000: "\n".join(x.user_text for x in turns)[:budget]
    module.sanitize_secrets = lambda text: text
    sys.modules["trimemory.adapters"] = module
    setattr(sys.modules["trimemory"], "adapters", module)
    import trimemory.adapters
try:
    import trimemory.providers
except ImportError:
    module = types.ModuleType("trimemory.providers")
    module.LLMProvider = object
    module.create_provider = lambda config: None
    sys.modules["trimemory.providers"] = module
    setattr(sys.modules["trimemory"], "providers", module)
    import trimemory.providers
try:
    import trimemory.strategies
except ImportError:
    module = types.ModuleType("trimemory.strategies")
    class FakeStrategy:
        def build_stage1_request(self, session):
            return StrategyLLMRequest("system", "user", {}, "stage1_extraction")
        def build_active_remember_request(self, instruction, **kwargs):
            return StrategyLLMRequest("system", instruction, {}, "active_remember")
        def parse_stage1_result(self, raw_json, default_workspace=""):
            return Stage1ExtractionResult(**raw_json)
        def run_consolidation(self, provider, dirty_records, current_l0_summary, current_l1_handbook, mode, superseded_records=None, revoked_rules=None, allow_shrink=False):
            result = provider.generate_structured(system_prompt="", user_prompt="", json_schema={}, schema_name="memory_consolidation")
            for record in dirty_records:
                try:
                    extraction = json.loads(record.raw_memory)
                except (ValueError, TypeError):
                    continue
                if isinstance(extraction, dict):
                    result["updated_l0_summary"] += "".join("- " + value + "\n" for value in extraction.get("extracted_preferences", []))
            return ConsolidationPatch(**result, processed_ids=[x.id for x in dirty_records])
    module.get_strategy = lambda name: FakeStrategy()
    sys.modules["trimemory.strategies"] = module
    setattr(sys.modules["trimemory"], "strategies", module)
    import trimemory.strategies

from trimemory.pipelines import run_consolidate, run_remember, run_scan
from trimemory.sync_targets import sync_instruction_targets
from trimemory.ui import create_ui_server


class FakeProvider:
    def __init__(self, callback=None, fail=False):
        self.calls = []
        self.callback = callback
        self.fail = fail
    def generate_structured(self, **kwargs):
        self.calls.append(kwargs)
        if self.callback:
            self.callback()
        if self.fail:
            raise ProviderError("temporary provider failure")
        if kwargs["schema_name"] == "memory_consolidation":
            return {"updated_l0_summary": "## General Tips\n- 保持安全\n\n## User preferences\n- 中文\n",
                    "updated_l1_handbook": "# Memory\n\n# Task Group: example\n记录\n",
                    "tips_list": ["保持安全"], "preferences_list": ["中文"], "changelog": "updated"}
        return {"should_retain": True, "category": "preference", "title": "语言偏好", "slug": "language",
                "tags": ["语言"], "workspace": "", "rollout_summary": "默认使用中文",
                "extracted_tips": ["保持安全"], "extracted_preferences": ["默认使用中文"], "superseded_slugs": []}


class FakeAdapter:
    def __init__(self, path, key="codex:sample"):
        self.path, self.key, self.parses = path, key, 0
    def discover_files(self):
        return [(self.key, self.path, self.path.stat().st_mtime)]
    def parse_session(self, path, unignored_at=0.0):
        self.parses += 1
        content = path.read_text(encoding="utf-8")
        return CanonicalSession(self.key, "codex", "sample", "/project", str(path), path.stat().st_mtime,
                                turns=[CanonicalTurn(content, "answer")], has_nomem="#nomem" in content,
                                skip_reason="codex_subagent" if "SUBAGENT" in content else None)


class SandboxTest(IsolatedMemoryTestCase):
    def setUp(self):
        super().setUp()
        self.env_internal = patch.dict(os.environ, {"TRIMEMORY_INTERNAL": "0", "AGY_MEMORY_INTERNAL": "0"})
        self.env_internal.start()
        self.addCleanup(self.env_internal.stop)
        self.target = self.root / "agent" / "AGENTS.md"
        self.target.parent.mkdir()
        self.target.write_text("# Agent\n\nKeep this.\n", encoding="utf-8")
        self.cfg = AppConfig()
        self.cfg.instruction_targets = [str(self.target)]
        self.cfg.ingest.enabled_adapters = ["codex"]
        self.provider = FakeProvider()
    def session(self, content="hello", age=8000):
        path = self.root / "session.txt"
        path.write_text(content, encoding="utf-8")
        os.utime(path, (time.time() - age, time.time() - age))
        return FakeAdapter(path)
    def scan(self, adapter, provider=None):
        with patch("trimemory.adapters.get_adapter", return_value=adapter):
            return run_scan(memory_home=self.home, config=self.cfg, provider_override=provider or self.provider)

    def test_sync_idempotent_preserves_content_and_handles_invalid_markers(self):
        original = b"before\r\n\r\n<!-- BEGIN TRIMEMORY -->\r\nold\r\n<!-- END TRIMEMORY -->\r\nafter\r\n"
        self.target.write_bytes(original)
        kwargs = dict(l0_summary="## General Tips\n- test", targets=[str(self.target)], memory_home=self.home)
        result = sync_instruction_targets(**kwargs)
        self.assertEqual(result[0]["status"], "updated")
        self.assertEqual(Path(result[0]["backup"]).read_bytes(), original)
        new = self.target.read_bytes()
        self.assertTrue(new.startswith(b"before\r\n\r\n"))
        self.assertTrue(new.endswith(b"\r\nafter\r\n"))
        self.assertIn(b"Progressive 3-tier memory recall", new)
        self.assertNotIn(b"trimemory remember --instruction", new)
        self.assertEqual(sync_instruction_targets(**kwargs)[0]["status"], "unchanged")
        self.target.write_text("<!-- BEGIN TRIMEMORY -->broken", encoding="utf-8")
        self.assertEqual(sync_instruction_targets(**kwargs)[0]["status"], "invalid_markers")
        missing = sync_instruction_targets(l0_summary="", targets=[str(self.root / "missing/file")], memory_home=self.home)
        self.assertEqual(missing[0]["status"], "skipped_missing_dir")
        large_target = self.root / "large_AGENTS.md"
        large_target.write_text("# Header\n\n" + ("Rule line padding.\n" * 350), encoding="utf-8")
        huge_l0 = (
            "## User Profile\n用户画像说明。\n\n"
            "## User preferences\n" + "".join(f"- 早期偏好条目 {i}: " + ("详述" * 40) + "\n" for i in range(40)) + "- 最新偏好条目_TAIL_CHECK\n\n"
            "## General Tips\n" + "".join(f"- 早期工程准则 {i}: " + ("细节" * 50) + "\n" for i in range(45)) + "- 最新工程准则_TAIL_CHECK\n\n"
            "## What's in Memory\n" + "".join(f"### OldProj{i}\n- rollouts/old-{i}.md\n\n" for i in range(60)) + "### LatestProj_TAIL_CHECK\n- notes/new.md\n"
        )
        res_large = sync_instruction_targets(l0_summary=huge_l0, targets=[str(large_target)], memory_home=self.home)
        self.assertEqual(res_large[0]["status"], "updated")
        self.assertTrue(res_large[0]["compacted"])
        synced_bytes = large_target.read_bytes()
        self.assertLessEqual(len(synced_bytes), 23000)
        synced_text = synced_bytes.decode("utf-8")
        self.assertIn("<!-- BEGIN TRIMEMORY -->", synced_text)
        self.assertIn("<!-- END TRIMEMORY -->", synced_text)
        self.assertIn("最新偏好条目_TAIL_CHECK", synced_text)
        self.assertIn("最新工程准则_TAIL_CHECK", synced_text)
        self.assertIn("LatestProj_TAIL_CHECK", synced_text)
        self.assertEqual(sync_instruction_targets(l0_summary=huge_l0, targets=[str(large_target)], memory_home=self.home)[0]["status"], "unchanged")

    def test_scan_internal_idle_and_subagent_are_llm_free(self):
        with patch.dict(os.environ, {"TRIMEMORY_INTERNAL": "1"}):
            self.assertEqual(run_scan(memory_home=self.home), {"status": "skipped_internal"})
        adapter = self.session(age=1)
        self.assertEqual(self.scan(adapter)["processed"], 0)
        self.assertEqual(adapter.parses, 0)
        adapter = self.session("SUBAGENT", age=8000)
        self.assertEqual(self.scan(adapter)["skipped"], 1)
        self.assertEqual(self.provider.calls, [])
        skipped = StateManager(memory_home=self.home).list_sessions()[0]
        self.assertFalse(skipped.get("ignored", False))
        st = StateManager(memory_home=self.home)
        st.save({"conversations": {"legacy-uuid": {"lastExtractedAt": 1700000000, "last_extracted_mtime": 1700000000}}})
        self.assertFalse(st.should_scan("agy:legacy-uuid", 1700000000.65, idle_seconds=7200, now=1700010000))
        self.assertTrue(st.should_scan("agy:legacy-uuid", 1700000001.05, idle_seconds=7200, now=1700010000))
        self.assertEqual(skipped["skip_reason"], "codex_subagent")

    def test_scan_rejects_nomem_added_during_llm_and_deletes_dirty_record(self):
        adapter = self.session()
        engine = StorageEngine(memory_home=self.home)
        engine.upsert_record(MemoryRecord(id=adapter.key, source_agent="codex", slug="old", category="rollout", title="old", summary="old"))
        provider = FakeProvider(callback=lambda: adapter.path.write_text("#nomem", encoding="utf-8"))
        result = self.scan(adapter, provider)
        self.assertEqual(result["ignored"], 1)
        self.assertIsNone(engine.get_record(adapter.key))
        self.assertTrue(StateManager(memory_home=self.home).list_sessions()[0]["ignored"])
        self.assertEqual(len(provider.calls), 1)

    def test_provider_failure_does_not_advance_watermark(self):
        adapter = self.session()
        result = self.scan(adapter, FakeProvider(fail=True))
        self.assertEqual(result["failed"], 1)
        state = StateManager(memory_home=self.home)
        self.assertTrue(state.should_scan(adapter.key, adapter.path.stat().st_mtime, idle_seconds=7200))
        self.assertIn("temporary provider failure", (self.home / "sync/logs/scan.log").read_text(encoding="utf-8"))

    @unittest.skipUnless(REAL_STORAGE, "requires real file locks")
    def test_direct_ignore_wins_race_before_scan_commit(self):
        original = self.session()
        entering_commit, release = threading.Event(), threading.Event()
        class PausedAdapter(FakeAdapter):
            def parse_session(self, path, unignored_at=0.0):
                session = super().parse_session(path, unignored_at=unignored_at)
                if self.parses == 2:
                    entering_commit.set()
                    if not release.wait(5):
                        raise TimeoutError("test did not release commit")
                return session
        adapter = PausedAdapter(original.path, original.key)
        outcome, failures = [], []
        def scan_thread():
            try:
                outcome.append(self.scan(adapter))
            except Exception as exc:
                failures.append(exc)
        thread = threading.Thread(target=scan_thread)
        thread.start()
        try:
            self.assertTrue(entering_commit.wait(5))
            StateManager(memory_home=self.home).set_ignored(adapter.key, ignored=True, reason="cli")
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(outcome[0]["written"], 0)
        self.assertIsNone(StorageEngine(memory_home=self.home).get_record(adapter.key))
        self.assertEqual(list((self.home / "rollouts").glob("*.md")), [])
        self.assertEqual(list((self.home / "notes").glob("*.md")), [])

    def test_rejected_watermark_rolls_back_record(self):
        adapter = self.session()
        with patch.object(StateManager, "mark_extracted", return_value={"committed": False, "ignored": True}):
            result = self.scan(adapter)
        self.assertEqual(result["written"], 0)
        self.assertIsNone(StorageEngine(memory_home=self.home).get_record(adapter.key))

    @unittest.skipUnless(REAL_STORAGE, "requires real storage rollback")
    def test_rejected_watermark_restores_existing_consolidated_record(self):
        adapter = self.session()
        engine = StorageEngine(memory_home=self.home)
        old = engine.upsert_record(MemoryRecord(id=adapter.key, slug="old", source_agent="codex",
            category="rollout", title="old", summary="old contents"), mark_consolidated=True)
        with patch.object(StateManager, "mark_extracted", return_value={"committed": False, "ignored": True}):
            self.assertEqual(self.scan(adapter)["written"], 0)
        restored = engine.get_record(adapter.key)
        self.assertEqual(restored.summary, old.summary)
        self.assertEqual(restored.consolidated_at, old.consolidated_at)
        self.assertIn("old contents", (self.home / restored.source_file).read_text(encoding="utf-8"))
        self.assertEqual(engine.count_dirty_records(), 0)

    @unittest.skipUnless(REAL_STORAGE, "requires real file locks")
    def test_ignore_during_commit_is_serialized_after_watermark(self):
        adapter = self.session()
        in_commit, release, committed, ignored = (threading.Event() for _ in range(4))
        original = StateManager.mark_extracted
        def paused_mark(state, *args, **kwargs):
            if kwargs.get("_state_locked"):
                in_commit.set()
                if not release.wait(5):
                    raise TimeoutError("test did not release watermark")
                result = original(state, *args, **kwargs)
                committed.set()
                return result
            return original(state, *args, **kwargs)
        outcome, failures = [], []
        def scan_thread():
            try:
                outcome.append(self.scan(adapter))
            except Exception as exc:
                failures.append(exc)
        def ignore_thread():
            try:
                StateManager(memory_home=self.home).set_ignored(adapter.key, ignored=True)
                if not committed.is_set():
                    failures.append(AssertionError("ignore completed before commit released its state lock"))
                ignored.set()
            except Exception as exc:
                failures.append(exc)
        with patch.object(StateManager, "mark_extracted", paused_mark):
            scan = threading.Thread(target=scan_thread)
            scan.start()
            ignore = None
            try:
                self.assertTrue(in_commit.wait(5))
                ignore = threading.Thread(target=ignore_thread)
                ignore.start()
                self.assertFalse(ignored.wait(0.1))
            finally:
                release.set()
                scan.join(5)
                if ignore:
                    ignore.join(5)
        self.assertFalse(scan.is_alive())
        self.assertFalse(ignore.is_alive())
        self.assertEqual(failures, [])
        self.assertTrue(ignored.is_set())
        self.assertEqual(outcome[0]["written"], 1)
        self.assertTrue(StateManager(memory_home=self.home).list_sessions(ignored_only=True))

    def test_passive_scan_does_not_deactivate_superseded_guesses(self):
        engine = StorageEngine(memory_home=self.home)
        engine.upsert_record(MemoryRecord(id="old", slug="old", source_agent="manual", category="tip", title="old", summary="old"))
        class GuessProvider(FakeProvider):
            def generate_structured(self, **kwargs):
                result = super().generate_structured(**kwargs)
                result["superseded_slugs"] = ["old"]
                return result
        self.assertEqual(self.scan(self.session(), GuessProvider())["written"], 1)
        self.assertTrue(engine.get_record("old").is_active)

    def test_task_group_does_not_write_or_advance_watermark(self):
        class TaskGroupProvider(FakeProvider):
            def generate_structured(self, **kwargs):
                result = super().generate_structured(**kwargs)
                result["category"] = "task_group"
                return result
        adapter = self.session()
        self.assertEqual(self.scan(adapter, TaskGroupProvider())["failed"], 1)
        self.assertIsNone(StorageEngine(memory_home=self.home).get_record(adapter.key))
        self.assertTrue(StateManager(memory_home=self.home).should_scan(adapter.key, adapter.path.stat().st_mtime))
        with self.assertRaises(ValueError):
            run_remember(instruction="new task group", category="task_group", memory_home=self.home,
                         config=self.cfg, stage1_provider_override=self.provider, stage2_provider_override=self.provider)

    def test_ignore_then_unignore_during_llm_rejects_stale_extraction(self):
        adapter = self.session()
        def change_privacy():
            state = StateManager(memory_home=self.home)
            state.set_ignored(adapter.key, ignored=True)
            state.set_ignored(adapter.key, ignored=False)
        result = self.scan(adapter, FakeProvider(callback=change_privacy))
        self.assertEqual(result["skipped"], 1)
        self.assertIsNone(StorageEngine(memory_home=self.home).get_record(adapter.key))
        self.assertTrue(StateManager(memory_home=self.home).should_scan(adapter.key, adapter.path.stat().st_mtime))

    def test_unignore_only_extracts_timestamped_new_turns(self):
        adapter = self.session()
        state = StateManager(memory_home=self.home)
        state.set_ignored(adapter.key, ignored=True)
        state.set_ignored(adapter.key, ignored=False)
        _, unignored_at = state.can_commit_session(adapter.key)
        class FullTranscriptAdapter(FakeAdapter):
            def parse_session(self, path, unignored_at=0.0):
                result = super().parse_session(path, unignored_at=unignored_at)
                result.turns = [CanonicalTurn("old private", "", unignored_at - 10),
                                CanonicalTurn("unknown private", "", 0),
                                CanonicalTurn("new allowed", "", unignored_at + 10)]
                return result
        adapter = FullTranscriptAdapter(adapter.path, adapter.key)
        import trimemory.strategies
        strategy = trimemory.strategies.get_strategy(self.cfg.strategy)
        original = strategy.build_stage1_request
        seen = []
        def capture(session):
            seen.extend(turn.user_text for turn in session.turns)
            return original(session)
        with patch.object(strategy, "build_stage1_request", side_effect=capture), \
             patch("trimemory.strategies.get_strategy", return_value=strategy):
            self.assertEqual(self.scan(adapter)["written"], 1)
        self.assertEqual(seen, ["new allowed"])

    def test_gate_result_does_not_advance_watermark_after_session_changes(self):
        adapter = self.session()
        class GateProvider(FakeProvider):
            def generate_structured(self, **kwargs):
                result = super().generate_structured(**kwargs)
                result["should_retain"] = False
                return result
        result = self.scan(adapter, GateProvider(callback=lambda: adapter.path.write_text("new content", encoding="utf-8")))
        self.assertEqual(result["skipped"], 1)
        sessions = StateManager(memory_home=self.home).list_sessions()
        self.assertFalse(sessions and sessions[0].get("last_extracted_mtime"))

    def test_scan_then_batch_consolidation_and_broadcast(self):
        adapter = self.session()
        result = self.scan(adapter)
        self.assertEqual(result["written"], 1)
        engine = StorageEngine(memory_home=self.home)
        record = engine.get_record(adapter.key)
        self.assertIsNone(record.consolidated_at)
        self.assertEqual(json.loads(record.raw_memory)["extracted_preferences"], ["默认使用中文"])
        provider = FakeProvider()
        with patch("trimemory.adapters.get_adapter", return_value=adapter):
            result = run_consolidate(memory_home=self.home, config=self.cfg, provider_override=provider)
        self.assertEqual(result["processed_count"], 1)
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(engine.count_dirty_records(), 0)
        self.assertIn("<!-- BEGIN TRIMEMORY -->", self.target.read_text(encoding="utf-8"))

    @unittest.skipUnless(REAL_STORAGE, "requires real storage")
    def test_ignore_cli_purges_dirty_session_but_keeps_consolidated(self):
        from trimemory.cli import main
        engine = StorageEngine(memory_home=self.home)
        dirty = MemoryRecord(id="codex:dirty", slug="dirty", source_agent="codex", category="rollout", title="dirty", summary="private")
        archived = MemoryRecord(id="codex:archived", slug="archived", source_agent="codex", category="rollout", title="archived", summary="private")
        clean = MemoryRecord(id="codex:clean", slug="clean", source_agent="codex", category="rollout", title="clean", summary="old")
        engine.upsert_record(dirty)
        engine.upsert_record(archived)
        engine.archive_record(archived.id)
        engine.upsert_record(clean, mark_consolidated=True)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--home", str(self.home), "ignore", "--session", dirty.id]), 0)
            self.assertEqual(main(["--home", str(self.home), "ignore", "--session", archived.id]), 0)
            self.assertEqual(main(["--home", str(self.home), "ignore", "--session", clean.id]), 0)
        self.assertIsNone(engine.get_record(dirty.id))
        self.assertIsNone(engine.get_record(archived.id))
        self.assertIsNotNone(engine.get_record(clean.id))

    def test_late_nomem_is_checked_before_daily_consolidation(self):
        adapter = self.session()
        self.assertEqual(self.scan(adapter)["written"], 1)
        adapter.path.write_text("private #nomem", encoding="utf-8")
        provider = FakeProvider()
        with patch("trimemory.adapters.get_adapter", return_value=adapter):
            result = run_consolidate(memory_home=self.home, config=self.cfg, provider_override=provider)
        self.assertEqual(result["status"], "skipped_clean")
        self.assertEqual(provider.calls, [])
        self.assertIsNone(StorageEngine(memory_home=self.home).get_record(adapter.key))
        self.assertTrue(StateManager(memory_home=self.home).list_sessions(ignored_only=True))

    def test_daily_consolidation_purges_directly_ignored_dirty_record(self):
        adapter = self.session()
        self.assertEqual(self.scan(adapter)["written"], 1)
        state = StateManager(memory_home=self.home)
        state.set_ignored(adapter.key, ignored=True, reason="cli")
        provider = FakeProvider()
        result = run_consolidate(memory_home=self.home, config=self.cfg, provider_override=provider)
        self.assertEqual(result["status"], "skipped_clean")
        self.assertIsNone(StorageEngine(memory_home=self.home).get_record(adapter.key))
        self.assertEqual(provider.calls, [])

    def test_resumed_archived_session_creates_and_updates_versioned_record(self):
        adapter = self.session()
        self.assertEqual(self.scan(adapter)["written"], 1)
        engine = StorageEngine(memory_home=self.home)
        engine.archive_record(adapter.key)
        adapter.path.write_text("resumed", encoding="utf-8")
        newer = time.time() - 7500
        os.utime(adapter.path, (newer, newer))
        self.assertEqual(self.scan(adapter)["written"], 1)
        self.assertFalse(engine.get_record(adapter.key).is_active)
        version = StateManager(memory_home=self.home).list_sessions()[0]["record_id"]
        self.assertTrue(version.startswith(adapter.key + "@"))
        self.assertTrue(engine.get_record(version).is_active)
        adapter.path.write_text("resumed again", encoding="utf-8")
        os.utime(adapter.path, (newer + 1, newer + 1))
        self.assertEqual(self.scan(adapter)["written"], 1)
        self.assertEqual(StateManager(memory_home=self.home).list_sessions()[0]["record_id"], version)

    def test_clean_consolidate_never_calls_provider(self):
        StorageEngine(memory_home=self.home)
        started = time.perf_counter()
        result = run_consolidate(memory_home=self.home, config=self.cfg, provider_override=self.provider)
        elapsed = time.perf_counter() - started
        self.assertEqual(result, {"status": "skipped_clean", "dirty_count": 0})
        self.assertEqual(self.provider.calls, [])
        self.assertLess(elapsed, 0.02, f"clean check took {elapsed:.3f}s")

    def test_remember_is_immediate_and_marks_record_consolidated(self):
        second = FakeProvider()
        result = run_remember(instruction="请记住默认使用中文", memory_home=self.home, config=self.cfg,
                              stage1_provider_override=self.provider, stage2_provider_override=second)
        self.assertEqual(result["status"], "ok")
        record = StorageEngine(memory_home=self.home).get_record(result["record"]["id"])
        self.assertIsNotNone(record.consolidated_at)
        self.assertGreaterEqual(record.consolidated_at, record.updated_at)
        self.assertEqual(StorageEngine(memory_home=self.home).count_dirty_records(), 0)
        self.assertEqual([x["schema_name"] for x in self.provider.calls], ["active_remember"])
        self.assertEqual([x["schema_name"] for x in second.calls], ["memory_consolidation"])
        self.assertIn("默认使用中文", self.target.read_text(encoding="utf-8"))

    def test_remember_can_create_runbook(self):
        result = run_remember(instruction="记住这个手册", category="runbook", memory_home=self.home,
                              config=self.cfg, stage1_provider_override=self.provider,
                              stage2_provider_override=FakeProvider())
        self.assertEqual(result["record"]["category"], "runbook")
        self.assertTrue((self.home / result["record"]["source_file"]).is_file())

    @unittest.skipUnless(REAL_STORAGE, "requires real strategy and storage")
    def test_failed_remember_retry_revokes_slug_and_exact_l0_block(self):
        engine = StorageEngine(memory_home=self.home)
        engine.save_rules(tips=["old stored rule", "same\n  first", "same\n  second", "keep rule"], preferences=[])
        engine.upsert_record(MemoryRecord(id="old-record", slug="known-slug", source_agent="manual", category="tip",
                                          title="old stored rule", summary="old stored rule"), mark_consolidated=True)
        class Revoker(FakeProvider):
            def generate_structured(provider, **kwargs):
                self.assertIn("known-slug", kwargs["user_prompt"])
                value = super(Revoker, provider).generate_structured(**kwargs)
                value.update(category="tip", title="new rule", slug="new-rule", rollout_summary="new rule",
                             extracted_tips=["new rule"], extracted_preferences=[], superseded_slugs=["known-slug"],
                             revoked_rules=["same\n  first"])
                return value
        class Batch(FakeProvider):
            def generate_structured(provider, **kwargs):
                return {"updated_l0_summary": "## General Tips\n- new rule\n\n## User preferences\n",
                        "updated_l1_handbook": "# Memory\n", "tips_list": ["new rule"],
                        "preferences_list": [], "changelog": "retry"}
        with self.assertRaises(ProviderError):
            run_remember(instruction="废除旧规则", memory_home=self.home, config=self.cfg,
                         stage1_provider_override=Revoker(), stage2_provider_override=FakeProvider(fail=True))
        self.assertTrue(engine.get_record("old-record").is_active)
        self.assertEqual(engine.count_dirty_records(), 1)
        result = run_consolidate(memory_home=self.home, config=self.cfg, provider_override=Batch())
        self.assertEqual(result["status"], "ok")
        self.assertFalse(engine.get_record("old-record").is_active)
        rules = engine.get_rules()["tips"]
        self.assertNotIn("old stored rule", rules)
        self.assertNotIn("same\n  first", rules)
        self.assertIn("same\n  second", rules)
        self.assertIn("keep rule", rules)
        self.assertIn("new rule", rules)
        self.assertEqual(engine.count_dirty_records(), 0)

    def test_remember_honors_rejection_and_keeps_retained_record_on_stage2_failure(self):
        class FalseProvider(FakeProvider):
            def generate_structured(self, **kwargs):
                result = super().generate_structured(**kwargs)
                result.update(should_retain=False, title="", slug="", rollout_summary="")
                return result
        original_target = self.target.read_text(encoding="utf-8")
        result = run_remember(instruction="记住已有偏好", memory_home=self.home, config=self.cfg,
                              stage1_provider_override=FalseProvider(), stage2_provider_override=FakeProvider(fail=True))
        self.assertEqual(result["status"], "skipped_not_retained")
        self.assertEqual(StorageEngine(memory_home=self.home).count_dirty_records(), 0)
        with self.assertRaises(ProviderError):
            run_remember(instruction="记住这个偏好", memory_home=self.home, config=self.cfg,
                         stage1_provider_override=FakeProvider(), stage2_provider_override=FakeProvider(fail=True))
        engine = StorageEngine(memory_home=self.home)
        self.assertEqual(engine.count_dirty_records(), 1)
        self.assertEqual(engine.get_dirty_records()[0].summary, "默认使用中文")
        self.assertEqual(self.target.read_text(encoding="utf-8"), original_target)

    @unittest.skipUnless(REAL_STORAGE, "requires real storage and strategy")
    def test_revocation_preserves_multiline_unrelated_rules_and_old_record_on_failure(self):
        engine = StorageEngine(memory_home=self.home)
        l0 = ("## General Tips\n规则前言。\n- 废除旧规则\n  旧规则的续行。\n"
              "- 保留其他规则\n  需要完整保留的续行。\n  - 嵌套细节\n\n"
              "## User preferences\n偏好前言。\n- 保留中文\n  偏好续行。\n")
        (self.home / "index/memory_summary.md").write_text(l0, encoding="utf-8")
        engine.upsert_record(MemoryRecord(id="old", slug="same-slug", source_agent="manual", category="tip",
                                          title="废除旧规则", summary="废除旧规则"), mark_consolidated=True)
        class ReplaceProvider(FakeProvider):
            def __init__(self, slug="same-slug"):
                super().__init__()
                self.slug = slug
            def generate_structured(self, **kwargs):
                result = super().generate_structured(**kwargs)
                result.update(category="tip", title="新规则", slug=self.slug, rollout_summary="新规则",
                              extracted_tips=["新规则"], extracted_preferences=[], superseded_slugs=["same-slug"])
                return result
        class Consolidator(FakeProvider):
            def generate_structured(self, **kwargs):
                return {"updated_l0_summary": "## General Tips\n- 新规则\n\n## User preferences\n- 保留中文\n",
                        "updated_l1_handbook": "# Memory\n", "tips_list": ["新规则"],
                        "preferences_list": [], "changelog": "replace"}
        with self.assertRaises(ProviderError):
            run_remember(instruction="替换旧规则", memory_home=self.home, config=self.cfg,
                         stage1_provider_override=ReplaceProvider("failed-change"), stage2_provider_override=FakeProvider(fail=True))
        self.assertTrue(engine.get_record("old").is_active)
        self.assertEqual(engine.read_l0_summary(), l0)
        self.assertEqual(engine.count_dirty_records(), 1)
        result = run_remember(instruction="替换旧规则", memory_home=self.home, config=self.cfg,
                              stage1_provider_override=ReplaceProvider(), stage2_provider_override=Consolidator())
        self.assertFalse(engine.get_record("old").is_active)
        self.assertTrue(engine.get_record(result["record"]["id"]).is_active)
        summary = engine.read_l0_summary()
        self.assertNotIn("废除旧规则", summary)
        self.assertNotIn("旧规则的续行", summary)
        for text in ("规则前言。", "保留其他规则\n  需要完整保留的续行。\n  - 嵌套细节", "偏好前言。", "偏好续行。", "新规则"):
            self.assertIn(text, summary)

    def test_ui_http_crud_rules_sessions_and_security(self):
        server = create_ui_server(memory_home=self.home, port=0, config=self.cfg)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        base = "http://127.0.0.1:" + str(server.server_address[1])
        def request(path, method="GET", body=None, headers=None):
            payload = json.dumps(body).encode() if body is not None else None
            headers = dict(headers or {})
            if payload is not None:
                headers["Content-Type"] = "application/json"
            with urllib.request.urlopen(urllib.request.Request(base + path, data=payload, method=method, headers=headers), timeout=5) as response:
                content = response.read().decode("utf-8")
                return content if (path == "/" or path.startswith("/static/")) else json.loads(content)
        from trimemory.ui.server import STATIC_CSS_FILES, STATIC_JS_FILES, STATIC_ROUTES
        html = request("/")
        self.assertIn("TriMemory", html)
        css_positions = []
        for rel in STATIC_CSS_FILES:
            tag = f'<link rel="stylesheet" href="/static/{rel}">'
            self.assertIn(tag, html)
            css_positions.append(html.index(tag))
        self.assertEqual(css_positions, sorted(css_positions))
        js_positions = []
        for rel in STATIC_JS_FILES:
            tag = f'<script src="/static/{rel}"></script>'
            self.assertIn(tag, html)
            js_positions.append(html.index(tag))
        self.assertEqual(js_positions, sorted(js_positions))
        self.assertIn('<select id="edit-category">', html)
        css = "\n".join(request(f"/static/{rel}") for rel in STATIC_CSS_FILES)
        self.assertIn("button:disabled,input:disabled,select:disabled,textarea:disabled", css)
        i18n_js = request("/static/i18n.js")
        self.assertIn("__TRIMEMORY_I18N__", i18n_js)
        js = "\n".join(request(f"/static/{rel}") for rel in STATIC_JS_FILES if rel != "i18n.js")
        self.assertIn("主题组（由 Stage-2 维护，正文只读，可归档/恢复）", js)
        self.assertIn("function startNewMemory(", js)
        self.assertIn("skipAutoSelect: true", js)
        with urllib.request.urlopen(base + "/", timeout=5) as root_resp:
            csp = root_resp.headers.get("Content-Security-Policy", "")
            self.assertIn("img-src 'self' data:", csp)
            self.assertIn("script-src 'self'", csp)
            self.assertIn("style-src 'self' 'unsafe-inline'", csp)
            self.assertEqual(root_resp.headers.get("Content-Type"), "text/html; charset=utf-8")
        for route, (_filename, expected_mime) in STATIC_ROUTES.items():
            with urllib.request.urlopen(base + route, timeout=5) as static_resp:
                self.assertEqual(static_resp.status, 200, route)
                self.assertEqual(static_resp.headers.get("Content-Type"), expected_mime, route)
                self.assertEqual(static_resp.headers.get("X-Content-Type-Options"), "nosniff", route)
                self.assertGreater(len(static_resp.read()), 0, route)
            if route.startswith("/static/"):
                with self.assertRaises(urllib.error.HTTPError) as static_403:
                    request(route, headers={"Origin": "https://evil.example"})
                self.assertEqual(static_403.exception.code, 403, route)
                static_403.exception.close()
        for bad_static in ("/static/unknown.js", "/static/../server.py", "/static/%2e%2e/server.py"):
            with self.assertRaises(urllib.error.HTTPError) as static_404:
                request(bad_static)
            self.assertEqual(static_404.exception.code, 404)
            static_404.exception.close()
        with urllib.request.urlopen(base + "/favicon.ico", timeout=5) as icon:
            self.assertEqual(icon.status, 204)
            self.assertEqual(icon.read(), b"")
        from trimemory.ui.server import _parse_l0_hierarchy
        parsed_l0 = _parse_l0_hierarchy("## What's in Memory\n### SearXNG ('/Users/demo/searxng')\n- `notes/a.md` — summary\n")
        self.assertEqual(parsed_l0[0]["projects"][0]["display_name"], "SearXNG")
        self.assertEqual(parsed_l0[0]["projects"][0]["workspace_hint"], "/Users/demo/searxng")
        tree = request("/api/tree")
        self.assertIn("l0", tree)
        self.assertIn("l1", tree)
        self.assertIn("l2", tree)
        created = request("/api/memories", "POST", {"title": "first", "body": "网络 代理", "category": "note"})["record"]
        key = created["id"]
        self.assertEqual(request("/api/memories/" + key)["record"]["title"], "first")
        updated = request("/api/memories/" + key, "PUT", {"title": "second", "raw_memory": "updated body"})["record"]
        self.assertEqual(updated["raw_memory"], "updated body")
        self.assertIn("updated body", (self.home / updated["source_file"]).read_text(encoding="utf-8"))
        self.assertEqual(request("/api/memories?q=updated")["memories"][0]["id"], key)
        structured = MemoryRecord(id="structured", slug="structured", source_agent="codex", category="rollout",
                                  title="source", summary="original", raw_memory=json.dumps({"rollout_summary": "original",
                                  "extracted_tips": ["keep"], "extracted_preferences": []}))
        StorageEngine(memory_home=self.home).upsert_record(structured)
        edited = request("/api/memories/structured", "PUT", {"raw_memory": "updated explanation"})["record"]
        self.assertEqual(edited["summary"], "updated explanation")
        self.assertEqual(json.loads(edited["raw_memory"])["extracted_tips"], ["keep"])
        self.assertIn("updated explanation", (self.home / edited["source_file"]).read_text(encoding="utf-8"))
        book = request("/api/memories", "POST", {"title": "Runbook", "raw_memory": "instructions", "category": "runbook"})["record"]
        book_path = self.home / book["source_file"]
        if REAL_STORAGE:
            helper = book_path.parent / "scripts/tool.txt"
            helper.parent.mkdir()
            helper.write_text("keep", encoding="utf-8")
        book = request("/api/memories/" + book["id"], "PUT", {"raw_memory": "updated instructions"})["record"]
        self.assertIn("updated instructions", book_path.read_text(encoding="utf-8"))
        self.assertTrue(request("/api/memories/" + book["id"], "DELETE")["deleted"])
        if REAL_STORAGE:
            self.assertEqual(helper.read_text(encoding="utf-8"), "keep")
        unsupported = MemoryRecord(id="task-group", slug="task-group", source_agent="manual", category="task_group", title="task-group")
        if REAL_STORAGE:
            (self.home / "knowledge_base/memory.md").write_text("# Task Group: task-group\n\nBody\n", encoding="utf-8")
            unsupported.source_file = "knowledge_base/memory.md"
        StorageEngine(memory_home=self.home).upsert_record(unsupported, write_markdown=False)
        with self.assertRaises(urllib.error.HTTPError) as unsupported_create:
            request("/api/memories", "POST", {"title": "group", "category": "task_group", "body": "no"})
        self.assertEqual(unsupported_create.exception.code, 400)
        unsupported_create.exception.close()
        with self.assertRaises(urllib.error.HTTPError) as unsupported_edit:
            request("/api/memories/task-group", "PUT", {"raw_memory": "unsafe"})
        self.assertEqual(unsupported_edit.exception.code, 400)
        unsupported_edit.exception.close()
        with self.assertRaises(urllib.error.HTTPError) as unsupported_delete:
            request("/api/memories/task-group", "DELETE")
        self.assertEqual(unsupported_delete.exception.code, 400)
        unsupported_delete.exception.close()
        self.assertFalse(request("/api/memories/task-group/archive", "POST", {"active": False})["record"]["is_active"])
        self.assertTrue(request("/api/memories/task-group/archive", "POST", {"active": True})["record"]["is_active"])
        self.assertFalse(request("/api/memories/" + key + "/archive", "POST", {"active": False})["record"]["is_active"])
        self.assertTrue(request("/api/memories/" + key + "/archive", "POST", {"active": True})["record"]["is_active"])
        self.assertEqual(request("/api/rules", "PUT", {"tips": ["安全"], "preferences": ["中文"], "sync": True})["synced_targets"][0]["status"], "updated")
        self.assertIn("安全", self.target.read_text(encoding="utf-8"))
        StorageEngine(memory_home=self.home).upsert_record(MemoryRecord(
            id="codex:one", slug="session-one", source_agent="codex", category="rollout", title="private", summary="private"))
        request("/api/sessions/ignore", "POST", {"session_key": "codex:one", "ignored": True})
        self.assertTrue(request("/api/sessions")["sessions"][0]["ignored"])
        self.assertIsNone(StorageEngine(memory_home=self.home).get_record("codex:one"))
        request("/api/sessions/ignore", "POST", {"session_key": "codex:one", "ignored": False})
        self.assertFalse(request("/api/sessions")["sessions"][0]["ignored"])
        self.assertIn("stats", request("/api/stats"))
        self.assertIn("actions", request("/api/stats"))
        initial_actions = request("/api/actions")["actions"]
        self.assertFalse(initial_actions["consolidate"]["running"])
        self.assertEqual(initial_actions["consolidate"]["status"], "idle")

        entered_consolidate = threading.Event()
        release_consolidate = threading.Event()
        consolidate_calls = []

        def slow_consolidate(**kwargs):
            consolidate_calls.append(kwargs)
            entered_consolidate.set()
            release_consolidate.wait(timeout=5.0)
            return {"status": "skipped_clean", "dirty_count": 0}

        action_results = []
        with patch("trimemory.pipelines.run_consolidate", side_effect=slow_consolidate):
            t1 = threading.Thread(target=lambda: action_results.append(request("/api/actions/consolidate", "POST", {})))
            t1.start()
            self.assertTrue(entered_consolidate.wait(timeout=5.0))
            running_snapshot = request("/api/actions")["actions"]["consolidate"]
            self.assertTrue(running_snapshot["running"])
            self.assertEqual(running_snapshot["status"], "running")
            self.assertGreater(running_snapshot["run_id"], 0)
            t2 = threading.Thread(target=lambda: action_results.append(request("/api/actions/consolidate", "POST", {})))
            t2.start()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if request("/api/actions")["actions"]["consolidate"].get("waiters", 0) >= 1:
                    break
                time.sleep(0.02)
            release_consolidate.set()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

        self.assertEqual(len(consolidate_calls), 1)
        self.assertEqual(len(action_results), 2)
        self.assertEqual(action_results[0]["status"], "skipped_clean")
        self.assertEqual(action_results[1]["status"], "skipped_clean")
        finished_snapshot = request("/api/actions")["actions"]["consolidate"]
        self.assertFalse(finished_snapshot["running"])
        self.assertEqual(finished_snapshot["status"], "ok")
        self.assertEqual(finished_snapshot["result"]["status"], "skipped_clean")
        sched0 = request("/api/schedule")
        self.assertEqual(sched0["schedule"]["scan_interval_minutes"], 30)
        self.assertEqual(sched0["schedule"]["consolidate_hour"], 4)
        self.assertEqual(sched0["schedule"]["language"], "auto")
        self.assertFalse(sched0["launchd"]["managed"])
        sched1 = request("/api/schedule", "PUT", {
            "scan_interval_minutes": 45,
            "idle_minutes": 90,
            "consolidate_hour": 3,
            "consolidate_minute": 15,
            "language": "zh",
        })
        self.assertEqual(sched1["schedule"]["scan_interval_minutes"], 45)
        self.assertEqual(sched1["schedule"]["idle_minutes"], 90)
        self.assertEqual(sched1["schedule"]["consolidate_hour"], 3)
        self.assertEqual(sched1["schedule"]["consolidate_minute"], 15)
        self.assertEqual(sched1["schedule"]["language"], "zh")
        saved_cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_cfg["schedule"]["scan_interval_minutes"], 45)
        self.assertEqual(saved_cfg["ingest"]["idle_seconds"], 5400)
        self.assertEqual(saved_cfg["language"], "zh")
        with self.assertRaises(urllib.error.HTTPError) as bad_sched:
            request("/api/schedule", "PUT", {
                "scan_interval_minutes": 2,
                "idle_minutes": 60,
                "consolidate_hour": 25,
                "consolidate_minute": 0,
            })
        self.assertEqual(bad_sched.exception.code, 400)
        bad_sched.exception.close()
        with self.assertRaises(urllib.error.HTTPError) as denied:
            request("/api/actions/scan", "POST", {}, {"Origin": "https://evil.example"})
        self.assertEqual(denied.exception.code, 403)
        denied.exception.close()
        self.assertTrue(request("/api/memories/" + key, "DELETE")["deleted"])
        with self.assertRaises(urllib.error.HTTPError) as missing:
            request("/api/memories/" + key)
        self.assertEqual(missing.exception.code, 404)
        missing.exception.close()

    def test_cli_plists_and_installer_dry_run(self):
        for filename in ("local.trimemory.scan.plist", "local.trimemory.consolidate.plist"):
            with (ROOT / "launchd" / filename).open("rb") as handle:
                plist = plistlib.load(handle)
            self.assertEqual(plist["ProgramArguments"][0], "/usr/bin/python3")
        env = dict(os.environ, HOME=str(self.root), TRIMEMORY_HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1")
        before = sorted(str(x.relative_to(self.root)) for x in self.root.rglob("*"))
        result = subprocess.run([str(ROOT / "install.sh"), "--dry-run", "--enable-launchd"], env=env, capture_output=True, text=True, check=True)
        self.assertIn("no changes made", result.stdout)
        self.assertEqual(before, sorted(str(x.relative_to(self.root)) for x in self.root.rglob("*")))
        if REAL_STORAGE:
            note = subprocess.run([sys.executable, str(ROOT / "bin/trimemory"), "--home", str(self.home),
                                   "note", "--title", "CLI", "--body", "cli contents", "--json"],
                                  env=env, capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(note.stdout)["record"]["title"], "CLI")
            status = subprocess.run([sys.executable, str(ROOT / "bin/trimemory"), "status", "--json"],
                                    env=env, capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(status.stdout)["stats"]["active_count"], 1)
            book = subprocess.run([sys.executable, str(ROOT / "bin/trimemory"), "note", "--title", "Runbook",
                                   "--body", "steps", "--category", "runbook", "--json"],
                                  env=env, capture_output=True, text=True, check=True)
            self.assertTrue((self.home / json.loads(book.stdout)["record"]["source_file"]).is_file())

    def test_installer_in_sandbox_preserves_config_and_renders_plists(self):
        fakebin = self.root / "fake-bin"
        fakebin.mkdir()
        launchctl = fakebin / "launchctl"
        launchctl.write_text('#!/bin/sh\n[ "$1" = print ] && exit 1\nprintf "%s\\n" "$*" >> "$FAKE_LAUNCHCTL_LOG"\n', encoding="utf-8")
        launchctl.chmod(0o755)
        special_home = (self.root / "memory & spaces").resolve()
        log = self.root / "launchctl.log"
        env = dict(os.environ, HOME=str(self.root), TRIMEMORY_HOME=str(special_home),
                   PATH=str(fakebin) + os.pathsep + os.environ.get("PATH", ""),
                   FAKE_LAUNCHCTL_LOG=str(log), PYTHONDONTWRITEBYTECODE="1")
        subprocess.run([str(ROOT / "install.sh"), "--enable-launchd"], env=env, capture_output=True, text=True, check=True)
        config = special_home / "config.json"
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertTrue((self.root / ".local/bin/trimemory").is_symlink())
        from trimemory.ui.server import STATIC_CSS_FILES, STATIC_JS_FILES
        installed_static = self.root / ".local/opt/trimemory/src/trimemory/ui/static"
        for asset in ("index.html",) + STATIC_CSS_FILES + STATIC_JS_FILES:
            self.assertEqual((installed_static / asset).read_bytes(), (ROOT / "src/trimemory/ui/static" / asset).read_bytes())
        for name in ("local.trimemory.scan", "local.trimemory.consolidate"):
            with (self.root / "Library/LaunchAgents" / (name + ".plist")).open("rb") as handle:
                data = plistlib.load(handle)
            self.assertIn(str(special_home), data["ProgramArguments"])
        self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 2)
        from trimemory.config import ScheduleConfig
        from trimemory.launchd_ctl import apply_launchd_schedule
        with patch.dict(os.environ, env):
            ld_res = apply_launchd_schedule(special_home, ScheduleConfig(scan_interval_minutes=20, consolidate_hour=2, consolidate_minute=30))
        self.assertTrue(ld_res["managed"])
        self.assertEqual(ld_res["scan_interval_sec"], 1200)
        self.assertEqual(ld_res["consolidate_hour"], 2)
        self.assertEqual(ld_res["consolidate_minute"], 30)
        config.write_text('{"sentinel": true}\n', encoding="utf-8")
        subprocess.run([str(ROOT / "install.sh")], env=env, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(config.read_text(encoding="utf-8")), {"sentinel": True})

    def test_scan_quiet_noop_flag_and_launchd_plist(self):
        with (ROOT / "launchd" / "local.trimemory.scan.plist").open("rb") as handle:
            plist = plistlib.load(handle)
        self.assertIn("--quiet-noop", plist["ProgramArguments"])

        from trimemory import cli

        noop_payload = {
            "status": "ok",
            "processed": 0,
            "written": 0,
            "skipped": 0,
            "ignored": 0,
            "failed": 0,
            "pending_failures": 0,
            "deferred": 0,
            "errors": [],
        }
        buf = io.StringIO()
        with patch("trimemory.pipelines.run_scan", return_value=dict(noop_payload)), contextlib.redirect_stdout(buf):
            rc = cli.main(["--home", str(self.home), "scan", "--quiet-noop"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue(), "")

        buf_loud = io.StringIO()
        with patch("trimemory.pipelines.run_scan", return_value=dict(noop_payload)), contextlib.redirect_stdout(buf_loud):
            rc_loud = cli.main(["--home", str(self.home), "scan"])
        self.assertEqual(rc_loud, 0)
        self.assertEqual(json.loads(buf_loud.getvalue())["status"], "ok")

        active_payload = dict(noop_payload, processed=1, written=1)
        buf_work = io.StringIO()
        with patch("trimemory.pipelines.run_scan", return_value=active_payload), contextlib.redirect_stdout(buf_work):
            rc_work = cli.main(["--home", str(self.home), "scan", "--quiet-noop"])
        self.assertEqual(rc_work, 0)
        self.assertEqual(json.loads(buf_work.getvalue())["processed"], 1)

        fail_payload = dict(noop_payload, status="partial_failure", failed=1, errors=[{"error": "boom"}])
        buf_fail = io.StringIO()
        with patch("trimemory.pipelines.run_scan", return_value=fail_payload), contextlib.redirect_stdout(buf_fail):
            rc_fail = cli.main(["--home", str(self.home), "scan", "--quiet-noop"])
        self.assertEqual(rc_fail, 1)
        self.assertEqual(json.loads(buf_fail.getvalue())["failed"], 1)

    def test_ignore_decoupled_from_consolidate_lock_in_cli_and_ui(self):
        if not REAL_STORAGE:
            return
        import fcntl
        from trimemory import cli
        from trimemory.ui.server import create_ui_server

        engine = StorageEngine(memory_home=self.home)
        state = StateManager(memory_home=self.home)
        for idx, skey in enumerate(("codex:conv-cli", "codex:conv-ui")):
            engine.upsert_record(MemoryRecord(
                id=f"{skey}@1",
                slug=f"rec-{idx}",
                source_agent="codex",
                category="note",
                title=f"Note {idx}",
                summary="draft",
                raw_memory="draft",
            ))

        lock_path = self.home / "sync" / "consolidate.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        holder = lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            t0 = time.monotonic()
            out_cli = io.StringIO()
            with contextlib.redirect_stdout(out_cli):
                rc = cli.main(["--home", str(self.home), "ignore", "--session", "conv-cli", "--agent", "codex", "--json"])
            self.assertEqual(rc, 0)
            self.assertLess(time.monotonic() - t0, 4.0)
            cli_res = json.loads(out_cli.getvalue())
            self.assertTrue(cli_res["session"]["ignored"])
            self.assertTrue(cli_res["purge_deferred"])
            cli_sessions = {item["session_key"]: item for item in state.list_sessions()}
            self.assertTrue(cli_sessions["codex:conv-cli"]["ignored"])

            server = create_ui_server(memory_home=self.home, port=0)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=5)))

            t1 = time.monotonic()
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/sessions/ignore",
                data=json.dumps({"session_key": "codex:conv-ui", "ignored": True}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                ui_res = json.loads(resp.read().decode("utf-8"))
            self.assertLess(time.monotonic() - t1, 4.0)
            self.assertTrue(ui_res["session"]["ignored"])
            self.assertTrue(ui_res["purge_deferred"])
            ui_sessions = {item["session_key"]: item for item in state.list_sessions()}
            self.assertTrue(ui_sessions["codex:conv-ui"]["ignored"])
        finally:
            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
            holder.close()

        # Once consolidate lock is free, ignore succeeds cleanly with purge_deferred=False.
        out_free = io.StringIO()
        with contextlib.redirect_stdout(out_free):
            rc_free = cli.main(["--home", str(self.home), "ignore", "--session", "conv-free", "--agent", "codex", "--json"])
        self.assertEqual(rc_free, 0)
        self.assertFalse(json.loads(out_free.getvalue())["purge_deferred"])

    def test_ui_disk_sha_consistency_and_409_conflict_protection(self):
        if not REAL_STORAGE:
            return
        from trimemory.ui.server import create_ui_server

        server = create_ui_server(memory_home=self.home, port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=5)))
        base = f"http://127.0.0.1:{port}"

        def request(path, method="GET", body=None):
            data = json.dumps(body).encode("utf-8") if body is not None else None
            headers = {"Content-Type": "application/json"} if body is not None else {}
            with urllib.request.urlopen(urllib.request.Request(base + path, data=data, method=method, headers=headers), timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        created = request("/api/memories", "POST", {"title": "Disk Sync", "body": "initial body", "category": "note"})["record"]
        rec_id = created["id"]
        disk_path = self.home / created["source_file"]

        external_text = disk_path.read_text(encoding="utf-8").replace("initial body", "externally edited body")
        disk_path.write_text(external_text, encoding="utf-8")
        live_sha = hashlib.sha256(disk_path.read_bytes()).hexdigest()

        fetched = request(f"/api/memories/{rec_id}")["record"]
        self.assertEqual(fetched["raw_memory"], "externally edited body")
        self.assertEqual(fetched["source_sha256"], live_sha)
        self.assertNotEqual(fetched["version"], created["version"])
        # Re-computing _content_version on fetched fields must match fetched["version"].
        from trimemory.ui.server import _content_version
        expected_content = {
            key: fetched[key]
            for key in ("id", "title", "summary", "raw_memory", "workspace", "tags", "category",
                        "applicability", "is_active", "clean_status", "source_file", "source_sha256")
        }
        self.assertEqual(fetched["version"], _content_version(expected_content))

        # Both legacy PUT without expected_version and PUT with stale expected_version must fail 409 without clobbering disk.
        for payload in (
            {"raw_memory": "overwrite attempt"},
            {"raw_memory": "overwrite attempt", "expected_version": created["version"]},
        ):
            with self.assertRaises(urllib.error.HTTPError) as conflict:
                request(f"/api/memories/{rec_id}", "PUT", payload)
            self.assertEqual(conflict.exception.code, 409)
            conflict.exception.close()
        self.assertIn("externally edited body", disk_path.read_text(encoding="utf-8"))

        # Reindexing reconciles SQLite source_sha256 so editing succeeds with current version.
        request("/api/actions/reindex", "POST", {})
        self.assertFalse(request("/api/actions")["actions"]["reindex"]["running"])
        refreshed = request(f"/api/memories/{rec_id}")["record"]
        saved = request(f"/api/memories/{rec_id}", "PUT", {
            "raw_memory": "clean UI update",
            "expected_version": refreshed["version"],
        })["record"]
        self.assertEqual(saved["raw_memory"], "clean UI update")
        self.assertIn("clean UI update", disk_path.read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("node"), "Node.js required for browser-free UI logic verification")
    def test_ui_app_js_codex_copy_and_sequence_guards(self):
        from trimemory.ui.server import STATIC_DIR, STATIC_JS_FILES

        js_paths = [STATIC_DIR / rel for rel in STATIC_JS_FILES]
        app_js = "\n".join(
            (STATIC_DIR / rel).read_text(encoding="utf-8")
            for rel in STATIC_JS_FILES
            if rel != "i18n.js"
        )
        self.assertNotIn("Codex 预备视图", app_js)
        self.assertNotIn("绝不写入 <code>~/.codex/</code>", app_js)
        self.assertNotIn("本地预备专属规则源", app_js)
        self.assertIn("Codex 视图", app_js)
        self.assertIn("~/.codex/AGENTS.md", app_js)

        for js_path in js_paths:
            check = subprocess.run([shutil.which("node"), "--check", str(js_path)], capture_output=True, text=True)
            self.assertEqual(check.returncode, 0, msg=f"{js_path}: {check.stderr or check.stdout}")

        harness = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const jsFiles = process.argv.slice(1).map(p => [path.basename(p), fs.readFileSync(p, 'utf8')]);
const elements = new Map();
function makeEl(id) {
  return {
    id,
    value: '',
    innerHTML: '',
    textContent: '',
    hidden: false,
    disabled: false,
    readOnly: false,
    checked: false,
    tagName: 'DIV',
    dataset: {},
    style: {},
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener() {},
    querySelectorAll: () => [],
    querySelector: () => null,
    focus() {},
    click() {},
  };
}
const docStub = {
  documentElement: { lang: 'en' },
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, makeEl(id));
    return elements.get(id);
  },
  querySelectorAll: () => [],
  querySelector: () => makeEl('qs'),
  addEventListener() {},
};
const deferred = {};
function defer(key) {
  let resolve;
  const promise = new Promise(r => { resolve = r; });
  deferred[key] = { promise, resolve };
  return promise;
}
let apiImpl = async () => ({});
const store = {};
const context = {
  __TRIMEMORY_TEST_NO_BOOT__: true,
  document: docStub,
  localStorage: { getItem: k => store[k] || null, setItem: (k, v) => { store[k] = String(v); } },
  window: { location: { hash: '' }, history: { replaceState() {} }, addEventListener() {} },
  navigator: { clipboard: { writeText: async () => {} } },
  CSS: { escape: s => s },
  fetch: (url) => Promise.resolve(apiImpl(String(url).replace(/^\/api\//, ''))).then(body => ({ ok: true, json: async () => body })),
  setTimeout,
  clearTimeout,
  Promise,
  URLSearchParams,
  console,
  assert,
  defer,
  deferred,
  setApi(fn) { apiImpl = fn; },
  elements,
};
context.globalThis = context;
vm.createContext(context);
for (const [filename, code] of jsFiles) {
  vm.runInContext(code, context, { filename });
}
vm.runInContext(String.raw`
;globalThis.__runAssertions = async () => {
  assert.equal(l0ViewMeta('codex').label, 'Codex View');
  assert.match(l0ViewMeta('codex_only').ruleDesc, /~\/\.codex\/AGENTS\.md/);
  setUiLang('zh');
  assert.equal(l0ViewMeta('codex').label, 'Codex 视图');
  assert.match(l0ViewMeta('codex_only').ruleDesc, /~\/\.codex\/AGENTS\.md/);
  setUiLang('en');

  // 1. loadTree sequence guard
  let treeCall = 0;
  setApi(() => defer('tree' + (++treeCall)));
  const t1 = loadTree();
  const t2 = loadTree();
  deferred.tree2.resolve({ memory_home: '/new-home', default_l0_view: 'agy', l0: { sections: [] }, l1: { task_groups: [], archived_groups: [] }, l2: { notes: [], rollouts: [], runbooks: [], archived: [] } });
  await t2;
  deferred.tree1.resolve({ memory_home: '/stale-home', default_l0_view: 'shared', l0: { sections: [] }, l1: { task_groups: [], archived_groups: [] }, l2: { notes: [], rollouts: [], runbooks: [], archived: [] } });
  await t1;
  assert.equal(treeData.memory_home, '/new-home');

  // 2. selectRecord + loadMemories sequence guard
  activeGroupTitles = ['Group A'];
  setApi(path => {
    if (path === 'memories/slow') return defer('recSlow');
    if (path === 'memories/fast') return defer('recFast');
    if (path.startsWith('memories?')) return defer('list_' + path);
    return Promise.resolve({});
  });
  const s1 = selectRecord('slow');
  const s2 = selectRecord('fast');
  deferred.recFast.resolve({ record: { id: 'fast', title: 'Fast', category: 'note', source_agent: 'codex', summary: 'F', raw_memory: 'F', tags: [], is_active: 1 } });
  for (let i = 0; i < 6; i++) await Promise.resolve();
  const listFastKey = Object.keys(deferred).find(k => k.startsWith('list_'));
  deferred[listFastKey].resolve({ memories: [{ id: 'fast', category: 'note', title: 'Fast', is_active: 1 }] });
  await s2;
  deferred.recSlow.resolve({ record: { id: 'slow', title: 'Slow', category: 'note', source_agent: 'codex', summary: 'S', raw_memory: 'S', tags: [], is_active: 1 } });
  await s1;
  assert.equal(current.id, 'fast');
  assert.equal($('title').value, 'Fast');

  // 3. loadRules sequence guard
  setApi(path => {
    if (path === 'rules?view=shared') return defer('rulesShared');
    if (path === 'rules?view=agy_only') return defer('rulesAgy');
    if (path === 'stats') return Promise.resolve({ instruction_targets: ['~/.codex/AGENTS.md'], instruction_target_details: [{ target: '~/.codex/AGENTS.md', view: 'codex' }], sync_budgets: [] });
    return Promise.resolve({});
  });
  activeRuleView = 'shared';
  const r1 = loadRules();
  activeRuleView = 'agy_only';
  const r2 = loadRules();
  deferred.rulesAgy.resolve({ readonly: false, tips: ['agy-tip'], preferences: [] });
  await r2;
  deferred.rulesShared.resolve({ readonly: false, tips: ['stale-shared-tip'], preferences: [] });
  await r1;
  assert.deepEqual(currentRulesPayload.tips, ['agy-tip']);
  assert.equal($('tips').value, 'agy-tip');

  // 4. loadPrivacy sequence guard
  let privCall = 0;
  setApi(path => path === 'sessions' ? defer('sess' + (++privCall)) : Promise.resolve({ stats: {}, schedule: { consolidate_hour: 4, consolidate_minute: 0 } }));
  const p1 = loadPrivacy();
  const p2 = loadPrivacy();
  deferred.sess2.resolve({ sessions: [{ session_key: 'codex:new', ignored: false }] });
  await p2;
  deferred.sess1.resolve({ sessions: [{ session_key: 'codex:stale', ignored: true }] });
  await p1;
  assert.equal(allSessions.length, 1);
  assert.equal(allSessions[0].session_key, 'codex:new');
};`, context, { filename: 'test-assertions.js' });

context.__runAssertions().catch(err => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run([shutil.which("node"), "-e", harness, *[str(p) for p in js_paths]], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_installer_restarts_running_detached_ui_and_ignores_stale_pid(self):
        if not REAL_STORAGE:
            return
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        resolved_home = self.home.resolve()
        env = dict(os.environ, HOME=str(self.root), TRIMEMORY_HOME=str(resolved_home), PYTHONDONTWRITEBYTECODE="1")

        def stop_sandbox_ui():
            launcher = self.root / ".local/bin/trimemory"
            exe = [str(launcher)] if launcher.exists() else [sys.executable, str(ROOT / "bin/trimemory")]
            subprocess.run(exe + ["--home", str(resolved_home), "ui", "--stop"], env=env, capture_output=True, text=True)

        self.addCleanup(stop_sandbox_ui)

        # Install once, then start detached UI from the installed sandbox runtime.
        subprocess.run([str(ROOT / "install.sh")], env=env, capture_output=True, text=True, check=True)
        launcher = self.root / ".local/bin/trimemory"
        started = subprocess.run(
            [str(launcher), "--home", str(resolved_home), "ui", "--port", str(port), "--detach", "--no-open"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(started.returncode, 0, msg=started.stderr or started.stdout)
        old_pid = json.loads(started.stdout)["pid"]
        pid_file = resolved_home / "sync/ui.pid"
        self.assertTrue(pid_file.is_file())
        self.assertEqual(json.loads(pid_file.read_text(encoding="utf-8"))["pid"], old_pid)

        # Dry run reports planned UI restart without stopping or restarting the live process.
        dry = subprocess.run([str(ROOT / "install.sh"), "--dry-run"], env=env, capture_output=True, text=True, check=True)
        self.assertIn(f"127.0.0.1:{port}", dry.stdout)
        self.assertEqual(json.loads(pid_file.read_text(encoding="utf-8"))["pid"], old_pid)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/stats", timeout=5) as resp:
            self.assertEqual(resp.status, 200)

        # Real install detects running ui.pid, restarts detached UI on the same port, and replaces PID.
        reinstalled = subprocess.run([str(ROOT / "install.sh")], env=env, capture_output=True, text=True, check=True)
        self.assertIn(f"UI restarted on http://127.0.0.1:{port}/", reinstalled.stdout)
        new_info = json.loads(pid_file.read_text(encoding="utf-8"))
        self.assertNotEqual(new_info["pid"], old_pid)
        self.assertEqual(new_info["port"], port)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/stats", timeout=5) as resp:
            stats = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(Path(stats["memory_home"]).resolve(), resolved_home)

        # Dead / stale ui.pid is ignored cleanly without spawning UI.
        stop_sandbox_ui()
        pid_file.write_text(json.dumps({"pid": 999999, "port": port, "home": str(resolved_home)}) + "\n", encoding="utf-8")
        clean_install = subprocess.run([str(ROOT / "install.sh")], env=env, capture_output=True, text=True, check=True)
        self.assertNotIn("UI restarted", clean_install.stdout)
        with self.assertRaises((urllib.error.URLError, OSError)):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/stats", timeout=1)

    def test_installer_ui_launchd_keepalive_and_kickstart(self):
        with (ROOT / "launchd" / "local.trimemory.ui.plist").open("rb") as handle:
            template = plistlib.load(handle)
        self.assertEqual(template["Label"], "local.trimemory.ui")
        self.assertEqual(template["ProgramArguments"][0], "/usr/bin/python3")
        self.assertTrue(template["KeepAlive"])
        self.assertTrue(template["RunAtLoad"])
        self.assertIn("--no-open", template["ProgramArguments"])

        fakebin = self.root / "fake-bin-ui"
        fakebin.mkdir()
        loaded_flag = self.root / "ui-loaded.flag"
        log = self.root / "launchctl-ui.log"
        launchctl = fakebin / "launchctl"
        launchctl.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = print ]; then\n'
            '  [ -f "$FAKE_UI_LOADED" ] && exit 0 || exit 1\n'
            'fi\n'
            'printf "%s\\n" "$*" >> "$FAKE_LAUNCHCTL_LOG"\n'
            'if [ "$1" = bootstrap ]; then\n'
            '  : > "$FAKE_UI_LOADED"\n'
            'elif [ "$1" = bootout ]; then\n'
            '  rm -f "$FAKE_UI_LOADED"\n'
            'fi\n',
            encoding="utf-8",
        )
        launchctl.chmod(0o755)
        special_home = (self.root / "ui memory & spaces").resolve()
        env = dict(
            os.environ,
            HOME=str(self.root),
            TRIMEMORY_HOME=str(special_home),
            PATH=str(fakebin) + os.pathsep + os.environ.get("PATH", ""),
            FAKE_LAUNCHCTL_LOG=str(log),
            FAKE_UI_LOADED=str(loaded_flag),
            PYTHONDONTWRITEBYTECODE="1",
        )

        # Dry run reports UI launchd plan without touching disk or launchctl.
        dry = subprocess.run([str(ROOT / "install.sh"), "--dry-run", "--enable-ui-launchd"], env=env, capture_output=True, text=True, check=True)
        self.assertIn("UI keep-alive", dry.stdout)
        self.assertFalse((self.root / "Library/LaunchAgents/local.trimemory.ui.plist").exists())
        self.assertFalse(log.exists())

        # Enable UI launchd renders plist and bootstraps it.
        enabled = subprocess.run([str(ROOT / "install.sh"), "--enable-ui-launchd"], env=env, capture_output=True, text=True, check=True)
        self.assertIn("UI launchd keep-alive enabled", enabled.stdout)
        plist_path = self.root / "Library/LaunchAgents/local.trimemory.ui.plist"
        self.assertTrue(plist_path.is_file())
        with plist_path.open("rb") as handle:
            rendered = plistlib.load(handle)
        self.assertIn(str(special_home), rendered["ProgramArguments"])
        self.assertTrue(rendered["KeepAlive"])
        self.assertTrue(any(line.startswith("bootstrap ") and "local.trimemory.ui.plist" in line for line in log.read_text(encoding="utf-8").splitlines()))

        # Subsequent plain install detects loaded launchd UI and kickstarts it instead of detached restart.
        dry2 = subprocess.run([str(ROOT / "install.sh"), "--dry-run"], env=env, capture_output=True, text=True, check=True)
        self.assertIn("kickstart launchd service local.trimemory.ui", dry2.stdout)
        reinstall = subprocess.run([str(ROOT / "install.sh")], env=env, capture_output=True, text=True, check=True)
        self.assertIn("UI launchd service restarted (local.trimemory.ui)", reinstall.stdout)
        self.assertTrue(any(line.startswith("kickstart -k ") and "local.trimemory.ui" in line for line in log.read_text(encoding="utf-8").splitlines()))


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from trimemory.config import AppConfig
from trimemory.models import MemoryRecord
from trimemory.pipelines import run_consolidate, run_remember
from trimemory.pipelines.async_pipeline import sync_current_instructions
from trimemory.storage import StateManager, StorageEngine


class ExtractionProvider:
    def generate_structured(self, **kwargs):
        return {"should_retain": True, "category": "tip", "title": "new rule", "slug": "new-rule",
                "workspace": "", "tags": [], "rollout_summary": "new rule", "scope": "global",
                "applicability": "universal", "extracted_tips": ["new rule"], "extracted_preferences": [],
                "superseded_slugs": ["old-id"], "revoked_rules": []}


class ConsolidationProvider:
    def generate_structured(self, **kwargs):
        return {"updated_l0_summary": "## General Tips\n- new rule\n\n## User preferences\n",
                "updated_l1_handbook": "# Memory\n", "tips_list": ["new rule"],
                "preferences_list": [], "changelog": "replacement"}


class ConsolidationRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="trimemory-consolidation-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "memory"
        env = patch.dict(os.environ, {
            "HOME": str(self.root), "TRIMEMORY_HOME": str(self.home),
            "TRIMEMORY_AGY_BRAIN_DIR": str(self.root / "agy"),
            "TRIMEMORY_CODEX_HOME": str(self.root / "codex"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.engine = StorageEngine(self.home)
        self.state = StateManager(self.home)
        self.target = self.root / "AGENTS.md"
        self.cfg = AppConfig(instruction_targets=[str(self.target)])
        self.engine.save_rules(tips=["old rule"], preferences=[])
        self.engine.upsert_record(MemoryRecord(id="old-id", source_agent="manual", slug="old-rule",
                                               category="tip", title="old rule", summary="old rule"),
                                  mark_consolidated=True)
        sync_current_instructions(self.engine, self.state, self.cfg)

    def remember(self) -> None:
        run_remember(instruction="replace old rule", memory_home=self.home, config=self.cfg,
                     stage1_provider_override=ExtractionProvider())

    def recover_without_model(self, *, sync_targets: bool = True):
        with patch("trimemory.providers.create_provider", side_effect=AssertionError("unexpected model call")):
            return run_consolidate(memory_home=self.home, config=self.cfg, sync_targets=sync_targets)

    def test_remember_resumes_retirement_and_sync_after_failure(self) -> None:
        with patch.object(StorageEngine, "deactivate_by_slugs", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                self.remember()
        self.assertEqual(self.engine.count_dirty_records(), 0)
        self.assertEqual(len(self.engine.pending_consolidations()), 1)
        self.assertTrue(self.engine.get_record("old-id").is_active)
        self.assertIn("old rule", self.target.read_text())
        result = self.recover_without_model()
        self.assertEqual(result["status"], "recovered_pending")
        self.assertFalse(self.engine.get_record("old-id").is_active)
        self.assertIn("new rule", self.target.read_text())
        self.assertNotIn("old rule", self.target.read_text())
        self.assertEqual(self.engine.pending_consolidations(), [])

    def test_sync_exception_keeps_followup_until_retry(self) -> None:
        with patch("trimemory.pipelines.async_pipeline.sync_current_instructions", side_effect=OSError("sync failed")):
            with self.assertRaises(OSError):
                self.remember()
        self.assertEqual(len(self.engine.pending_consolidations()), 1)
        self.assertFalse(self.engine.get_record("old-id").is_active)
        self.assertEqual(self.recover_without_model()["status"], "recovered_pending")
        self.assertIn("new rule", self.target.read_text())
        self.assertEqual(self.engine.pending_consolidations(), [])

    def test_sync_retry_does_not_repeat_completed_retirement(self) -> None:
        with patch("trimemory.pipelines.async_pipeline.sync_current_instructions", side_effect=OSError("sync failed")):
            with self.assertRaises(OSError):
                self.remember()
        self.assertEqual(self.engine.pending_consolidations()[0]["superseded_ids"], [])
        self.engine.archive_record("old-id", active=True)
        self.recover_without_model()
        self.assertTrue(self.engine.get_record("old-id").is_active)

    def test_batch_retirement_is_retried_without_calling_model_again(self) -> None:
        raw = ExtractionProvider().generate_structured()
        self.engine.upsert_record(MemoryRecord(id="remember-batch", source_agent="manual", slug="new-rule",
                                               category="tip", title="new rule", summary="new rule",
                                               raw_memory=json.dumps(raw)))
        with patch.object(StorageEngine, "deactivate_by_slugs", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                run_consolidate(memory_home=self.home, config=self.cfg, sync_targets=False,
                                provider_override=ConsolidationProvider())
        self.assertEqual(self.engine.count_dirty_records(), 0)
        self.assertEqual(self.recover_without_model(sync_targets=False)["status"], "recovered_pending")
        self.assertFalse(self.engine.get_record("old-id").is_active)
        self.assertEqual(self.engine.pending_consolidations(), [])

    def test_recovery_uses_exact_ids_and_preserves_deferred_sync(self) -> None:
        with patch.object(StorageEngine, "deactivate_by_slugs", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                self.remember()
        self.engine.delete_record("old-id")
        self.engine.upsert_record(MemoryRecord(id="different-id", source_agent="manual", slug="old-id",
                                               category="tip", title="unrelated", summary="unrelated"),
                                  mark_consolidated=True)
        self.assertEqual(self.recover_without_model(sync_targets=False)["status"], "sync_deferred")
        self.assertTrue(self.engine.get_record("different-id").is_active)
        self.assertEqual(len(self.engine.pending_consolidations()), 1)
        self.assertEqual(self.recover_without_model()["status"], "recovered_pending")
        self.assertTrue(self.engine.get_record("different-id").is_active)
        self.assertEqual(self.engine.pending_consolidations(), [])

    def test_followup_is_persisted_before_abrupt_process_exit(self) -> None:
        code = '''
import json, os, sys
from trimemory.config import AppConfig
from trimemory.pipelines import run_remember
from trimemory.storage import StorageEngine
class Provider:
    def generate_structured(self, **kwargs):
        return json.loads(sys.argv[3])
StorageEngine.deactivate_by_slugs = lambda *args, **kwargs: os._exit(86)
run_remember(instruction="replace", memory_home=sys.argv[1],
             config=AppConfig(instruction_targets=[sys.argv[2]]), stage1_provider_override=Provider())
'''
        payload = json.dumps(ExtractionProvider().generate_structured())
        child = subprocess.run([sys.executable, "-c", code, str(self.home), str(self.target), payload],
                               env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"), timeout=10)
        self.assertEqual(child.returncode, 86)
        self.assertEqual(self.engine.count_dirty_records(), 0)
        self.assertEqual(len(self.engine.pending_consolidations()), 1)
        self.assertEqual(self.recover_without_model()["status"], "recovered_pending")
        self.assertFalse(self.engine.get_record("old-id").is_active)
        self.assertIn("new rule", self.target.read_text())

    def test_failure_to_enqueue_rolls_back_summary_and_clean_marker(self) -> None:
        with self.engine._connect() as conn:
            conn.execute("CREATE TRIGGER fail_followup BEFORE INSERT ON pending_consolidations "
                         "BEGIN SELECT RAISE(ABORT, 'cannot enqueue'); END")
            conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.remember()
        self.assertEqual(self.engine.count_dirty_records(), 1)
        self.assertEqual(self.engine.pending_consolidations(), [])
        self.assertIn("old rule", self.engine.read_l0_summary())
        self.assertNotIn("new rule", self.engine.read_l0_summary())
        self.assertTrue(self.engine.get_record("old-id").is_active)


if __name__ == "__main__":
    unittest.main()

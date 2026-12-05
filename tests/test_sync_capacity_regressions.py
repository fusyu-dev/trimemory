from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from trimemory.cli import main
from trimemory.config import AppConfig, save_config
from trimemory.pipelines.async_pipeline import sync_current_instructions
from trimemory.storage import StateManager, StorageEngine
from trimemory.sync_targets import build_managed_block, sync_instruction_targets


class SyncCapacityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="trimemory-sync-capacity-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "memory"
        environment = patch.dict(os.environ, {
            "HOME": str(self.root),
            "TRIMEMORY_HOME": str(self.home),
            "TRIMEMORY_AGY_BRAIN_DIR": str(self.root / "agy"),
            "TRIMEMORY_CODEX_HOME": str(self.root / "codex"),
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.engine = StorageEngine(self.home)
        self.engine.save_rules(tips=["Important rule"], preferences=[])
        self.state = StateManager(self.home)
        self.target = self.root / "host" / "AGENTS.md"
        self.target.parent.mkdir()
        self.cfg = AppConfig()
        self.cfg.instruction_targets = [str(self.target)]

    def test_capacity_failure_preserves_target_and_stays_pending(self) -> None:
        old = "x" * 22950
        self.target.write_text(old, encoding="utf-8")
        result = sync_current_instructions(self.engine, self.state, self.cfg)[0]
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error_code"], "insufficient_space")
        self.assertEqual(self.target.read_text(encoding="utf-8"), old)
        self.assertTrue(self.state.load()["instruction_sync_pending"])

        # The same capacity failure is surfaced by the CLI and by dry-run.
        save_config(self.cfg, self.home)
        with contextlib.redirect_stdout(io.StringIO()):
            exit_code = main(["--home", str(self.home), "sync-instructions"])
        self.assertEqual(exit_code, 1)
        self.assertTrue(self.state.load()["instruction_sync_pending"])
        dry_run = sync_instruction_targets(
            l0_summary=self.engine.read_l0_summary(), targets=[str(self.target)],
            memory_home=self.home, dry_run=True,
        )[0]
        self.assertEqual(dry_run["error_code"], "insufficient_space")
        self.assertEqual(self.target.read_text(encoding="utf-8"), old)

    def test_capacity_failure_preserves_existing_managed_block(self) -> None:
        old = ("x" * 23000 + "\n<!-- BEGIN TRIMEMORY -->\n"
               "Existing memory entry\n<!-- END TRIMEMORY -->\n")
        self.target.write_text(old, encoding="utf-8")
        result = sync_instruction_targets(
            l0_summary=self.engine.read_l0_summary(), targets=[str(self.target)],
            memory_home=self.home,
        )[0]
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error_code"], "insufficient_space")
        self.assertEqual(self.target.read_text(encoding="utf-8"), old)

    def test_small_valid_entry_points_to_exact_disk_view_within_limit(self) -> None:
        summary = self.engine.read_l0_summary()
        l0_path = self.home.resolve() / "index" / "memory_summary.md"
        compact = build_managed_block(summary, self.home, max_bytes=512,
                                      full_l0_path=l0_path)
        self.assertIn(str(l0_path), compact)
        self.assertNotIn("Important rule", compact)
        # Two separator bytes and one trailing newline are added by the sync.
        prefix = "x" * (23000 - len(compact.encode("utf-8")) - 3)
        self.target.write_text(prefix, encoding="utf-8")
        result = sync_instruction_targets(l0_summary=summary, targets=[str(self.target)],
                                          memory_home=self.home)[0]
        self.assertEqual(result["status"], "updated")
        self.assertLessEqual(result["bytes"], 23000)
        self.assertIn(str(l0_path), self.target.read_text(encoding="utf-8"))

    def test_small_entry_rejects_missing_or_mismatched_l0(self) -> None:
        self.target.write_text("original", encoding="utf-8")
        for summary in ("A different summary", ""):
            if not summary:
                (self.home / "index" / "memory_summary.md").unlink()
            result = sync_instruction_targets(
                l0_summary=summary, targets=[str(self.target)], memory_home=self.home,
                max_target_file_bytes=512,
            )[0]
            self.assertEqual(result["status"], "error")
            self.assertEqual(result["error_code"], "insufficient_space")
            self.assertEqual(self.target.read_text(encoding="utf-8"), "original")


if __name__ == "__main__":
    unittest.main()

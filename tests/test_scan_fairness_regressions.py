from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trimemory.cli import main
from trimemory.config import AppConfig
from trimemory.models import CanonicalSession, CanonicalTurn, ProviderError
from trimemory.pipelines import run_scan
from trimemory.storage import StateManager, StorageEngine


class FixtureAdapter:
    def __init__(self, files: list[Path], fail_second: Path | None = None):
        self.files = files
        self.fail_second = fail_second
        self.parse_counts: dict[Path, int] = {}

    def discover_files(self):
        return [("codex:" + path.name, path, path.stat().st_mtime) for path in self.files]

    def parse_session(self, path: Path, *, unignored_at: float = 0.0):
        self.parse_counts[path] = self.parse_counts.get(path, 0) + 1
        if path == self.fail_second and self.parse_counts[path] == 2:
            raise OSError("transcript changed while checking")
        value = path.read_text(encoding="utf-8")
        return CanonicalSession(
            "codex:" + path.name, "codex", path.name, "/workspace/project", str(path),
            path.stat().st_mtime, [CanonicalTurn(value, "answer")], has_nomem="#nomem" in value,
        )


class FixtureProvider:
    def __init__(self):
        self.calls: list[str] = []

    def generate_structured(self, **kwargs):
        prompt = kwargs["user_prompt"]
        self.calls.append(prompt)
        if "FAIL" in prompt:
            raise ProviderError("session-specific extraction failure")
        return {
            "should_retain": True, "category": "rollout", "title": "Example", "slug": "example",
            "workspace": "/workspace/project", "tags": [], "rollout_summary": "Useful result",
            "extracted_tips": [], "extracted_preferences": [], "superseded_slugs": [],
            "revoked_rules": [], "scope": "project", "applicability": "universal",
        }


class ScanFairnessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="trimemory-scan-fairness-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "memory"
        env = patch.dict(os.environ, {
            "HOME": str(self.root),
            "TRIMEMORY_HOME": str(self.home),
            "TRIMEMORY_AGY_BRAIN_DIR": str(self.root / "agy"),
            "TRIMEMORY_CODEX_HOME": str(self.root / "codex"),
            "TRIMEMORY_INTERNAL": "0",
            "AGY_MEMORY_INTERNAL": "0",
        })
        env.start()
        self.addCleanup(env.stop)
        self.cfg = AppConfig()
        self.cfg.ingest.enabled_adapters = ["codex"]
        self.cfg.ingest.idle_seconds = 0
        self.cfg.ingest.max_scan_per_run = 4
        self.cfg.instruction_targets = []
        self.provider = FixtureProvider()

    def session(self, name: str, contents: str | bytes, age: int) -> Path:
        path = self.root / name
        path.write_bytes(contents if isinstance(contents, bytes) else contents.encode("utf-8"))
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
        return path

    def scan(self, adapter: FixtureAdapter):
        with patch("trimemory.adapters.get_adapter", return_value=adapter):
            return run_scan(memory_home=self.home, config=self.cfg, provider_override=self.provider)

    def test_failed_old_sessions_are_deferred_and_later_session_is_processed(self):
        paths = [self.session(str(index), "FAIL", 200 - index) for index in range(4)]
        paths.append(self.session("4", "healthy", 190))
        adapter = FixtureAdapter(paths)
        first = self.scan(adapter)
        self.assertEqual((first["status"], first["failed"], first["processed"]), ("partial_failure", 4, 4))
        self.assertEqual(len(self.provider.calls), 4)
        state = StateManager(self.home)
        self.assertTrue(state.should_scan("codex:0", paths[0].stat().st_mtime, idle_seconds=0))
        self.assertFalse(state.scan_retry_due("codex:0", paths[0].stat().st_mtime))

        second = self.scan(adapter)
        self.assertEqual((second["status"], second["deferred"], second["processed"], second["written"]),
                         ("partial_failure", 4, 1, 1))
        self.assertEqual(len(self.provider.calls), 5)
        self.assertIsNotNone(StorageEngine(self.home).get_record("codex:4"))

    def test_revised_failed_file_bypasses_backoff_and_detects_nomem(self):
        path = self.session("conversation", "FAIL", 200)
        adapter = FixtureAdapter([path])
        self.assertEqual(self.scan(adapter)["failed"], 1)
        calls = len(self.provider.calls)
        path.write_text("#nomem", encoding="utf-8")
        stamp = time.time() - 10
        os.utime(path, (stamp, stamp))
        result = self.scan(adapter)
        self.assertEqual(result["ignored"], 1)
        self.assertEqual(len(self.provider.calls), calls)
        self.assertTrue(StateManager(self.home).get_session_state("codex:conversation")["ignored"])

    def test_due_failures_do_not_take_priority_over_new_sessions(self):
        paths = [self.session(str(index), "FAIL", 200 - index) for index in range(4)]
        paths.append(self.session("4", "healthy", 190))
        adapter = FixtureAdapter(paths)
        self.assertEqual(self.scan(adapter)["failed"], 4)
        state = StateManager(self.home)
        data = state.load()
        for entry in data["conversations"].values():
            entry["scan_retry_after"] = 0
        state.save(data)
        result = self.scan(adapter)
        self.assertEqual((result["written"], result["failed"], result["processed"]), (1, 3, 4))
        self.assertIn("healthy", self.provider.calls[4])

    def test_stale_failed_attempt_does_not_defer_after_privacy_changes(self):
        path = self.session("conversation", "FAIL", 200)
        state = StateManager(self.home)
        class ChangingProvider:
            def generate_structured(self, **kwargs):
                state.set_ignored("codex:conversation", ignored=True)
                state.set_ignored("codex:conversation", ignored=False)
                raise ProviderError("failed after privacy change")
        self.provider = ChangingProvider()
        self.assertEqual(self.scan(FixtureAdapter([path]))["failed"], 1)
        self.assertTrue(state.scan_retry_due("codex:conversation", path.stat().st_mtime))
        self.assertNotIn("scan_retry_after", state.get_session_state("codex:conversation"))

    def test_failure_remains_visible_when_new_sessions_fill_run_limit(self):
        poison = [self.session("bad" + str(index), "FAIL", 300 - index) for index in range(4)]
        healthy = [self.session("good" + str(index), "healthy", 200 - index) for index in range(5)]
        adapter = FixtureAdapter(poison + healthy)
        self.assertEqual(self.scan(adapter)["failed"], 4)
        result = self.scan(adapter)
        self.assertEqual((result["written"], result["failed"], result["pending_failures"], result["status"]),
                         (4, 0, 4, "partial_failure"))

    def test_unreadable_or_changed_session_does_not_abort_following_candidates(self):
        bad = self.session("bad", b"\xff", 300)
        changed = self.session("changed", "healthy", 200)
        good = self.session("good", "healthy", 100)
        result = self.scan(FixtureAdapter([bad, changed, good], fail_second=changed))
        self.assertEqual((result["status"], result["failed"], result["written"]),
                         ("partial_failure", 2, 1))
        state = StateManager(self.home)
        self.assertFalse(state.scan_retry_due("codex:bad", bad.stat().st_mtime))
        self.assertFalse(state.scan_retry_due("codex:changed", changed.stat().st_mtime))
        self.assertIsNotNone(StorageEngine(self.home).get_record("codex:good"))

    def test_retry_becomes_due_and_success_clears_failure_metadata(self):
        state = StateManager(self.home)
        with patch("trimemory.storage.state.time.time", return_value=10_000):
            state.mark_scan_failed("codex:example", mtime=100, source_agent="codex", source_path="fixture")
        # Permanent errors default to long backoff (6h = 21_600s on first failure).
        self.assertFalse(state.scan_retry_due("codex:example", 100, now=31_599))
        self.assertTrue(state.scan_retry_due("codex:example", 100, now=31_600))
        self.assertTrue(state.scan_retry_due("codex:example", 101, now=10_001))
        # Transient errors use short backoff (5m = 300s on first failure).
        with patch("trimemory.storage.state.time.time", return_value=20_000):
            state.mark_scan_failed("codex:transient", mtime=100, source_agent="codex", source_path="fixture", retryable=True)
        self.assertFalse(state.scan_retry_due("codex:transient", 100, now=20_299))
        self.assertTrue(state.scan_retry_due("codex:transient", 100, now=20_300))
        state.mark_extracted("codex:example", mtime=100, source_agent="codex", source_path="fixture")
        self.assertNotIn("scan_retry_after", state.get_session_state("codex:example"))

    def test_cli_returns_failure_for_partial_scan(self):
        with patch("trimemory.cli._execute", return_value={"status": "partial_failure", "failed": 1}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["scan"]), 1)


if __name__ == "__main__":
    unittest.main()

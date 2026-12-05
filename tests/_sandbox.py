from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from trimemory.config import IngestConfig, default_instruction_targets, resolve_memory_home


def _detect_real_host_paths() -> tuple[Path, ...]:
    raw_home = os.environ.get("HOME", "").strip()
    base_home = Path(raw_home).expanduser().resolve() if raw_home else Path.home().resolve()
    tmp_root = Path(tempfile.gettempdir()).resolve()
    try:
        base_home.relative_to(tmp_root)
        return ()
    except ValueError:
        return (
            base_home / ".trimemory",
            base_home / ".agent-memory",
            base_home / ".gemini",
            base_home / ".codex",
        )


REAL_HOST_PROTECTED_PATHS: tuple[Path, ...] = _detect_real_host_paths()


class IsolatedMemoryTestCase(unittest.TestCase):
    """Base TestCase locking HOME, TRIMEMORY_HOME, AGY brain, and Codex home into a temp sandbox."""

    HOME_SUBDIR = "memory"
    TEMP_PREFIX = "trimemory-sandbox-"

    def setUp(self) -> None:
        super().setUp()
        self.sandbox_tmp = tempfile.TemporaryDirectory(prefix=self.TEMP_PREFIX)
        self.addCleanup(self.sandbox_tmp.cleanup)
        self.root = Path(self.sandbox_tmp.name).resolve()
        self.home = self.root / self.HOME_SUBDIR
        self.agy_brain_dir = self.root / ".gemini" / "antigravity" / "brain"
        self.codex_home_dir = self.root / ".codex"
        self._sandbox_env = patch.dict(
            os.environ,
            {
                "HOME": str(self.root),
                "TRIMEMORY_HOME": str(self.home),
                "TRIMEMORY_AGY_BRAIN_DIR": str(self.agy_brain_dir),
                "TRIMEMORY_CODEX_HOME": str(self.codex_home_dir),
            },
            clear=False,
        )
        self._sandbox_env.start()
        self.addCleanup(self._sandbox_env.stop)
        self.addCleanup(self._assert_no_host_path_leak)

    def _assert_inside_sandbox(self, candidate: Path, label: str) -> None:
        resolved = candidate.expanduser().resolve()
        try:
            resolved.relative_to(self.root)
        except ValueError as exc:
            raise AssertionError(
                f"{label} escaped sandbox {self.root}: {resolved}"
            ) from exc
        for protected in REAL_HOST_PROTECTED_PATHS:
            protected_resolved = protected.resolve()
            if resolved == protected_resolved or protected_resolved in resolved.parents:
                raise AssertionError(
                    f"{label} pointed into real host path {protected_resolved}: {resolved}"
                )

    def _assert_no_host_path_leak(self) -> None:
        self._assert_inside_sandbox(resolve_memory_home(), "resolve_memory_home()")
        ingest = IngestConfig()
        self._assert_inside_sandbox(ingest.resolve_agy_brain_dir(), "resolve_agy_brain_dir()")
        self._assert_inside_sandbox(ingest.resolve_codex_home_dir(), "resolve_codex_home_dir()")
        for target in default_instruction_targets():
            self._assert_inside_sandbox(Path(target), "default_instruction_targets()")

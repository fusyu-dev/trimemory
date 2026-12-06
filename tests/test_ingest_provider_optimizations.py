from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from email.utils import formatdate
from pathlib import Path
from unittest.mock import patch
from urllib import error

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trimemory.adapters.agy import AGYAdapter, _is_noise_workspace
from trimemory.adapters.base import SessionAdapter, iter_turn_windows, render_turns_with_budget
from trimemory.adapters.codex import CodexAdapter, _metadata
from trimemory.config import AppConfig, IngestConfig, ProviderConfig, load_config
from trimemory.models import CanonicalTurn, ProviderError
from trimemory.providers import create_provider
from trimemory.providers.agy_cli import cleanup_stale_agy_cli_brains
from trimemory.providers.base import post_json, run_cli


class _SandboxBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="trimemory-opt-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = patch.dict(
            os.environ,
            {
                "HOME": str(self.root),
                "TRIMEMORY_HOME": str(self.root / "memory"),
                "TRIMEMORY_AGY_BRAIN_DIR": str(self.root / "agy"),
                "TRIMEMORY_CODEX_HOME": str(self.root / "codex"),
                "OPENAI_API_KEY": "",
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.config = AppConfig(
            ingest=IngestConfig(
                agy_brain_dir=str(self.root / "agy"),
                codex_home_dir=str(self.root / "codex"),
            )
        )


class ConfigOptimizationTests(_SandboxBase):
    def test_defaults_and_presets(self) -> None:
        raw_cfg = ProviderConfig()
        self.assertEqual(raw_cfg.type, "openai-responses")
        self.assertEqual(raw_cfg.model, "gpt-6-luna")
        self.assertEqual(raw_cfg.reasoning_effort, "")

        app_cfg = AppConfig()
        self.assertEqual(app_cfg.language, "auto")
        self.assertEqual(app_cfg.stage1_provider.type, "openai-responses")
        self.assertEqual(app_cfg.stage1_provider.model, "gpt-6-luna")
        self.assertEqual(app_cfg.stage1_provider.reasoning_effort, "")
        self.assertEqual(app_cfg.stage1_provider.timeout_sec, 300)
        self.assertEqual(app_cfg.stage2_provider.type, "openai-responses")
        self.assertEqual(app_cfg.stage2_provider.model, "gpt-6.2-sol")
        self.assertEqual(app_cfg.stage2_provider.reasoning_effort, "")
        self.assertEqual(app_cfg.stage2_provider.timeout_sec, 300)
        self.assertEqual(
            app_cfg.provider_presets["openai_chat"]["model"],
            "gpt-6-luna",
        )
        self.assertEqual(app_cfg.provider_presets["codex_cli"]["model"], "gpt-6.2-sol")
        self.assertEqual(app_cfg.provider_presets["claude_cli"]["model"], "claude-sonnet-5-5")
        self.assertEqual(app_cfg.provider_presets["agy_cli"]["model"], "gemini-4-neon-medium")
        self.assertEqual(app_cfg.provider_presets["agy_cli"]["reasoning_effort"], "medium")
        self.assertEqual(app_cfg.provider_presets["agy_cli"]["timeout_sec"], 1800)
        with patch.dict(
            os.environ,
            {
                "TRIMEMORY_EXTRACT_MODEL": "env-extract-model",
                "TRIMEMORY_CONSOLIDATE_MODEL": "env-consolidate-model",
                "TRIMEMORY_LANGUAGE": "zh",
            },
        ):
            env_cfg = AppConfig()
            self.assertEqual(env_cfg.language, "zh")
            self.assertEqual(env_cfg.stage1_provider.model, "env-extract-model")
            self.assertEqual(env_cfg.stage2_provider.model, "env-consolidate-model")
            env_from_dict = AppConfig.from_dict({})
            self.assertEqual(env_from_dict.language, "zh")
            self.assertEqual(env_from_dict.stage1_provider.model, "env-extract-model")
            self.assertEqual(env_from_dict.stage2_provider.model, "env-consolidate-model")

    def test_from_dict_reasoning_effort_and_timeout_fallback(self) -> None:
        loaded_missing = load_config(self.root / "nonexistent-memory")
        self.assertEqual(loaded_missing.stage2_provider.timeout_sec, 300)
        self.assertEqual(loaded_missing.stage1_provider.reasoning_effort, "")
        self.assertEqual(loaded_missing.stage2_provider.reasoning_effort, "")

        agy_cfg = AppConfig.from_dict(
            {
                "stage1_provider": {"type": "agy-cli", "model": "custom-s1"},
                "stage2_provider": {"type": "agy-cli", "model": "custom-s2"},
            }
        )
        self.assertEqual(agy_cfg.stage1_provider.model, "custom-s1")
        self.assertEqual(agy_cfg.stage1_provider.reasoning_effort, "medium")
        self.assertEqual(agy_cfg.stage1_provider.timeout_sec, 1800)
        self.assertEqual(agy_cfg.stage2_provider.model, "custom-s2")
        self.assertEqual(agy_cfg.stage2_provider.reasoning_effort, "medium")
        self.assertEqual(agy_cfg.stage2_provider.timeout_sec, 300)

        explicit_empty = AppConfig.from_dict(
            {
                "stage1_provider": {"type": "agy-cli", "reasoning_effort": ""},
                "stage2_provider": {"type": "agy-cli", "reasoning_effort": "medium", "timeout_sec": 450},
            }
        )
        self.assertEqual(explicit_empty.stage1_provider.reasoning_effort, "")
        self.assertEqual(explicit_empty.stage2_provider.reasoning_effort, "medium")
        self.assertEqual(explicit_empty.stage2_provider.timeout_sec, 450)
        self.assertEqual(ProviderConfig.from_dict({}, "m").reasoning_effort, "")


class ProviderRetryClassificationTests(_SandboxBase):
    def test_provider_error_attributes(self) -> None:
        simple = ProviderError("single arg")
        self.assertEqual(str(simple), "single arg")
        self.assertFalse(simple.retryable)
        self.assertIsNone(simple.retry_after_sec)

        transient = ProviderError("rate limited", retryable=True, retry_after_sec=15.0)
        self.assertTrue(transient.retryable)
        self.assertEqual(transient.retry_after_sec, 15.0)

    def test_post_json_transient_classification_and_retry_after(self) -> None:
        cfg = ProviderConfig(base_url="http://127.0.0.1:9999/v1", api_key="k")
        for code in (408, 429, 500, 502, 503, 504):
            exc = error.HTTPError("http://127.0.0.1", code, "err", {"Retry-After": "45"}, io.BytesIO(b""))
            with patch("trimemory.providers.base.request.urlopen", side_effect=exc):
                with self.assertRaises(ProviderError) as ctx:
                    post_json(cfg, "/responses", {}, 10)
            self.assertTrue(ctx.exception.retryable, f"expected retryable for {code}")
            self.assertEqual(ctx.exception.retry_after_sec, 45.0)

        for code in (400, 401, 403, 404, 422):
            exc = error.HTTPError("http://127.0.0.1", code, "err", {"Retry-After": "45"}, io.BytesIO(b""))
            with patch("trimemory.providers.base.request.urlopen", side_effect=exc):
                with self.assertRaises(ProviderError) as ctx:
                    post_json(cfg, "/responses", {}, 10)
            self.assertFalse(ctx.exception.retryable, f"expected non-retryable for {code}")
            self.assertIsNone(ctx.exception.retry_after_sec)

        # Clamping int Retry-After [1.0, 3600.0]
        for raw, expected in (("0", 1.0), ("99999", 3600.0), ("garbage", None)):
            exc = error.HTTPError("http://127.0.0.1", 429, "err", {"Retry-After": raw}, io.BytesIO(b""))
            with patch("trimemory.providers.base.request.urlopen", side_effect=exc):
                with self.assertRaises(ProviderError) as ctx:
                    post_json(cfg, "/responses", {}, 10)
            self.assertEqual(ctx.exception.retry_after_sec, expected)

        # HTTP-date parsing (future and past clamping)
        future_date = formatdate(time.time() + 120, usegmt=True)
        exc_date = error.HTTPError("http://127.0.0.1", 503, "err", {"Retry-After": future_date}, io.BytesIO(b""))
        with patch("trimemory.providers.base.request.urlopen", side_effect=exc_date):
            with self.assertRaises(ProviderError) as ctx:
                post_json(cfg, "/responses", {}, 10)
        self.assertTrue(ctx.exception.retryable)
        self.assertIsNotNone(ctx.exception.retry_after_sec)
        self.assertGreaterEqual(ctx.exception.retry_after_sec, 100.0)
        self.assertLessEqual(ctx.exception.retry_after_sec, 130.0)

        past_date = formatdate(time.time() - 120, usegmt=True)
        exc_past = error.HTTPError("http://127.0.0.1", 503, "err", {"Retry-After": past_date}, io.BytesIO(b""))
        with patch("trimemory.providers.base.request.urlopen", side_effect=exc_past):
            with self.assertRaises(ProviderError) as ctx:
                post_json(cfg, "/responses", {}, 10)
        self.assertEqual(ctx.exception.retry_after_sec, 1.0)

        for net_exc in (error.URLError("conn refused"), TimeoutError("timed out"), socket.timeout("sock timeout")):
            with patch("trimemory.providers.base.request.urlopen", side_effect=net_exc):
                with self.assertRaises(ProviderError) as ctx:
                    post_json(cfg, "/responses", {}, 10)
            self.assertTrue(ctx.exception.retryable)

        with patch("trimemory.providers.base.request.urlopen", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")):
            with self.assertRaises(ProviderError) as ctx:
                post_json(cfg, "/responses", {}, 10)
        self.assertFalse(ctx.exception.retryable)

    @patch("trimemory.providers.base.subprocess.run")
    def test_cli_transient_classification(self, run) -> None:
        run.side_effect = subprocess.TimeoutExpired("agy", 10)
        with self.assertRaises(ProviderError) as ctx:
            run_cli(["agy"], prompt=None, timeout=10, cwd=str(self.root))
        self.assertTrue(ctx.exception.retryable)

        run.side_effect = None
        run.return_value = subprocess.CompletedProcess(["agy"], 3, stdout="", stderr="")
        with self.assertRaises(ProviderError) as ctx:
            run_cli(["agy"], prompt=None, timeout=10, cwd=str(self.root))
        self.assertTrue(ctx.exception.retryable)

        for stream_kw in (
            {"stdout": "HTTP 503", "stderr": ""},
            {"stdout": "", "stderr": "Error 429"},
            {"stdout": "No Capacity Available", "stderr": ""},
            {"stdout": "", "stderr": "RESOURCE_EXHAUSTED"},
            {"stdout": "", "stderr": "Rate Limit exceeded"},
            {"stdout": "Print Timeout reached", "stderr": ""},
            {"stdout": "", "stderr": "upstream Timed Out"},
        ):
            run.return_value = subprocess.CompletedProcess(["agy"], 1, **stream_kw)
            with self.assertRaises(ProviderError) as ctx:
                run_cli(["agy"], prompt=None, timeout=10, cwd=str(self.root))
            self.assertTrue(ctx.exception.retryable, f"expected retryable for {stream_kw}")

        for non_transient in ("invalid json schema", "duration_ms: 1503"):
            run.return_value = subprocess.CompletedProcess(["agy"], 1, stdout="", stderr=non_transient)
            with self.assertRaises(ProviderError) as ctx:
                run_cli(["agy"], prompt=None, timeout=10, cwd=str(self.root))
            self.assertFalse(ctx.exception.retryable)

        # cli_generic exit 0 invalid envelope but transient message in stderr
        cfg_claude = ProviderConfig(type="claude-cli", model="m", cli_bin="/fake/claude")
        run.return_value = subprocess.CompletedProcess(["claude"], 0, stdout="bad-json", stderr="429 rate limit")
        with self.assertRaises(ProviderError) as ctx:
            create_provider(cfg_claude).generate_structured(
                system_prompt="s", user_prompt="u", json_schema={"type": "object"}, schema_name="t"
            )
        self.assertTrue(ctx.exception.retryable)

        cfg_codex = ProviderConfig(type="codex-cli", model="m", cli_bin="/fake/codex")
        run.return_value = subprocess.CompletedProcess(["codex"], 0, stdout="503 no capacity available", stderr="")
        with self.assertRaises(ProviderError) as ctx:
            create_provider(cfg_codex).generate_structured(
                system_prompt="s", user_prompt="u", json_schema={"type": "object"}, schema_name="t"
            )
        self.assertTrue(ctx.exception.retryable)


class AGYCLIProviderOptimizationTests(_SandboxBase):
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}

    @patch("trimemory.providers.base.subprocess.run")
    def test_effort_flag_outer_timeout_and_brain_cleanup(self, run) -> None:
        cli_brain = self.root / ".gemini" / "antigravity-cli" / "brain"
        real_brain = self.root / ".gemini" / "antigravity" / "brain"
        conv_ok = "conv_ok_123456"
        conv_fail = "conv_fail_7890"
        (cli_brain / conv_ok).mkdir(parents=True)
        (cli_brain / conv_ok / "tmp.txt").write_text("x", encoding="utf-8")
        (cli_brain / conv_fail).mkdir(parents=True)
        (real_brain / conv_ok).mkdir(parents=True)
        (real_brain / conv_fail).mkdir(parents=True)

        run.return_value = subprocess.CompletedProcess(
            ["agy"],
            0,
            stdout=json.dumps({"conversation_id": conv_ok, "structured_output": {"ok": True}}),
            stderr="",
        )
        cfg = ProviderConfig(type="agy-cli", model="gemini-2.5-flash", cli_bin="/fake/agy", reasoning_effort="low")
        res = create_provider(cfg).generate_structured(
            system_prompt="sys", user_prompt="usr", json_schema=self.schema, schema_name="s", timeout_sec=60
        )
        self.assertEqual(res, {"ok": True})
        cmd = run.call_args.args[0]
        p_idx = cmd.index("-p")
        self.assertEqual(cmd[p_idx - 2:p_idx + 1], ["--effort", "low", "-p"])
        self.assertTrue(cmd[p_idx + 1].startswith("#nomem\n"))
        self.assertEqual(run.call_args.kwargs["timeout"], 75)
        self.assertFalse((cli_brain / conv_ok).exists())
        self.assertTrue((real_brain / conv_ok).is_dir())

        # Failure path still cleans up conversation_id from stderr/stdout
        run.return_value = subprocess.CompletedProcess(
            ["agy"],
            3,
            stdout="",
            stderr=json.dumps({"conversation_id": conv_fail, "error": "503 no capacity available"}),
        )
        with self.assertRaises(ProviderError) as ctx:
            create_provider(cfg).generate_structured(
                system_prompt="sys", user_prompt="usr", json_schema=self.schema, schema_name="s", timeout_sec=30
            )
        self.assertTrue(ctx.exception.retryable)
        self.assertFalse((cli_brain / conv_fail).exists())
        self.assertTrue((real_brain / conv_fail).is_dir())

        # TimeoutExpired with JSON stdout containing conversation_id still cleans up brain dir
        conv_to = "conv_timeout_999"
        (cli_brain / conv_to).mkdir(parents=True)
        run.side_effect = subprocess.TimeoutExpired(
            "agy", 45, output=json.dumps({"conversation_id": conv_to}).encode("utf-8"), stderr=b""
        )
        with self.assertRaises(ProviderError) as ctx:
            create_provider(cfg).generate_structured(
                system_prompt="sys", user_prompt="usr", json_schema=self.schema, schema_name="s", timeout_sec=30
            )
        self.assertTrue(ctx.exception.retryable)
        self.assertFalse((cli_brain / conv_to).exists())

        # Empty reasoning_effort omits --effort while keeping -p <prompt>
        run.side_effect = None
        run.return_value = subprocess.CompletedProcess(
            ["agy"], 0, stdout=json.dumps({"structured_output": {"ok": True}}), stderr=""
        )
        no_effort_cfg = ProviderConfig(type="agy-cli", model="m", cli_bin="/fake/agy")
        create_provider(no_effort_cfg).generate_structured(
            system_prompt="sys", user_prompt="usr", json_schema=self.schema, schema_name="s"
        )
        cmd_no_effort = run.call_args.args[0]
        self.assertNotIn("--effort", cmd_no_effort)
        self.assertTrue(cmd_no_effort[cmd_no_effort.index("-p") + 1].startswith("#nomem\n"))

    @patch("trimemory.providers.base.subprocess.run")
    def test_rejects_unsafe_conversation_id_and_symlink_brain_root(self, run) -> None:
        real_brain = self.root / ".gemini" / "antigravity" / "brain"
        target_dir = real_brain / "conv_safe_1234"
        target_dir.mkdir(parents=True)
        cli_parent = self.root / ".gemini" / "antigravity-cli"
        cli_parent.mkdir(parents=True)
        (cli_parent / "brain").symlink_to(real_brain, target_is_directory=True)

        run.return_value = subprocess.CompletedProcess(
            ["agy"],
            0,
            stdout=json.dumps({"conversation_id": "conv_safe_1234", "structured_output": {"ok": True}}),
            stderr="",
        )
        cfg = ProviderConfig(type="agy-cli", model="m", cli_bin="/fake/agy")
        create_provider(cfg).generate_structured(
            system_prompt="sys", user_prompt="usr", json_schema=self.schema, schema_name="s"
        )
        self.assertTrue(target_dir.is_dir())

    def test_cleanup_stale_agy_cli_brains_safety(self) -> None:
        cli_brain = self.root / ".gemini" / "antigravity-cli" / "brain"
        real_brain = self.root / ".gemini" / "antigravity" / "brain"
        cli_brain.mkdir(parents=True)
        real_brain.mkdir(parents=True)

        stale = cli_brain / "stale_dir_1"
        user_stale = cli_brain / "user_cli_dir_99"
        active_long = cli_brain / "active_long_internal"
        fresh = cli_brain / "fresh_dir_2"
        sym_target = self.root / "outside_dir"
        stale.mkdir()
        user_stale.mkdir()
        active_long.mkdir()
        fresh.mkdir()
        sym_target.mkdir()
        # Internal trimemory session marker inside stale dir -> eligible for cleanup
        stale_tx = stale / ".system_generated" / "logs" / "transcript.jsonl"
        stale_tx.parent.mkdir(parents=True)
        stale_tx.write_text('{"type":"USER_INPUT","content":"#nomem\\n<!-- trimemory-internal -->\\n"}\n', encoding="utf-8")
        # User's own agy CLI session without internal marker -> MUST NEVER be deleted even when old
        user_tx = user_stale / ".system_generated" / "logs" / "transcript.jsonl"
        user_tx.parent.mkdir(parents=True)
        user_tx.write_text('{"type":"USER_INPUT","content":"help me debug my server"}\n', encoding="utf-8")
        # Long-running internal session whose parent dir is old but child transcript was recently written -> MUST keep
        active_tx = active_long / ".system_generated" / "logs" / "transcript.jsonl"
        active_tx.parent.mkdir(parents=True)
        active_tx.write_text('{"type":"USER_INPUT","content":"#nomem\\n<!-- trimemory-internal -->\\n"}\n', encoding="utf-8")

        (cli_brain / "symlink_dir").symlink_to(sym_target, target_is_directory=True)
        (cli_brain / "regular_file.txt").write_text("keep", encoding="utf-8")
        (real_brain / "should_never_delete").mkdir()

        old_ts = time.time() - 7200
        for p in (stale_tx, stale_tx.parent, stale_tx.parent.parent, stale, user_tx, user_tx.parent, user_tx.parent.parent, user_stale, active_long, sym_target, real_brain / "should_never_delete"):
            os.utime(p, (old_ts, old_ts))

        removed = cleanup_stale_agy_cli_brains(cli_brain, max_age_sec=3600)
        self.assertEqual(removed, 1)
        self.assertFalse(stale.exists())
        self.assertTrue(user_stale.is_dir())
        self.assertTrue(active_long.is_dir())
        self.assertTrue(fresh.is_dir())
        self.assertTrue((cli_brain / "symlink_dir").is_symlink())
        self.assertTrue(sym_target.is_dir())
        self.assertTrue((cli_brain / "regular_file.txt").is_file())

        # Must refuse wrong root such as antigravity/brain
        self.assertEqual(cleanup_stale_agy_cli_brains(real_brain, max_age_sec=0), 0)
        self.assertTrue((real_brain / "should_never_delete").is_dir())

    def test_cleanup_conversations_db_and_presence_protects_user_sessions(self) -> None:
        import sqlite3
        cli_root = self.root / ".gemini" / "antigravity-cli"
        cli_brain = cli_root / "brain"
        conv_dir = cli_root / "conversations"
        pres_dir = cli_root / "presence"
        cli_brain.mkdir(parents=True, exist_ok=True)
        conv_dir.mkdir(parents=True, exist_ok=True)
        pres_dir.mkdir(parents=True, exist_ok=True)

        def make_conv_db(cid: str, payload: bytes, age_sec: int) -> Path:
            dbp = conv_dir / f"{cid}.db"
            conn = sqlite3.connect(str(dbp))
            conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_payload BLOB)")
            conn.execute("INSERT INTO steps (idx, step_payload) VALUES (0, ?)", (payload,))
            conn.commit()
            conn.close()
            lock_p = pres_dir / f"{cid}.lock"
            lock_p.write_text("1", encoding="utf-8")
            ts = time.time() - age_sec
            os.utime(dbp, (ts, ts))
            os.utime(lock_p, (ts, ts))
            return dbp

        internal_old = make_conv_db("internal_orphan_01", b"#nomem\n<!-- trimemory-internal -->\npayload", 7200)
        internal_fresh = make_conv_db("internal_fresh_02", b"#nomem\n<!-- trimemory-internal -->\npayload", 10)
        user_old = make_conv_db("user_cli_conv_03", b"help me refactor my rust project", 7200)

        removed = cleanup_stale_agy_cli_brains(cli_brain, max_age_sec=3600)
        self.assertEqual(removed, 1)
        self.assertFalse(internal_old.exists())
        self.assertFalse((pres_dir / "internal_orphan_01.lock").exists())
        self.assertTrue(internal_fresh.is_file())
        self.assertTrue(user_old.is_file())
        self.assertTrue((pres_dir / "user_cli_conv_03.lock").is_file())


class AdapterOptimizationTests(_SandboxBase):
    def test_iter_turn_windows_and_base_find_session_file(self) -> None:
        self.assertEqual(iter_turn_windows([], 100), [])
        t1 = CanonicalTurn("u1", "a1")
        t2 = CanonicalTurn("u2", "a2")
        t3 = CanonicalTurn("u3", "a3")
        self.assertEqual(iter_turn_windows([t1, t2], 500), [[t1, t2]])

        # Slice into windows within budget while preserving chronological order
        big = CanonicalTurn("x" * 120, "y" * 120)
        windows = iter_turn_windows([t1, t2, big, t3], 80)
        self.assertEqual(windows, [[t1, t2], [big], [t3]])
        for w in windows:
            if len(w) > 1:
                self.assertLessEqual(len(render_turns_with_budget(w, 80)), 80)

        class DummyAdapter(SessionAdapter):
            name = "dummy"
            def discover_files(self):
                return []
            def parse_session(self, path, *, unignored_at=0.0):
                raise NotImplementedError

        self.assertIsNone(DummyAdapter(self.config).find_session_file("dummy:1"))

    def test_agy_noise_workspace_filtering_and_dominant_aggregation(self) -> None:
        self.assertTrue(_is_noise_workspace(""))
        for noise in (
            "~/.gemini/config",
            "/Users/someone/.codex/sessions",
            "~/.local/opt/trimemory",
            "~/.cache/pip",
            "/tmp/scratch",
            "/private/tmp/scratch",
            "/var/folders/aa/bb/T",
            "/private/var/folders/aa/bb/T",
            "/System/Library",
            "/Library/Preferences",
            "/usr/bin",
            "/opt/homebrew/bin",
            "~/.trimemory/notes",
            "/",
        ):
            self.assertTrue(_is_noise_workspace(noise), f"expected noise: {noise}")

        self.assertFalse(_is_noise_workspace("/Users/demo/Documents/workspace/code/trimemory"))
        self.assertFalse(_is_noise_workspace("/Users/demo/Documents/workspace/doc/vps"))

        git_under_am = self.root / ".trimemory" / "custom-repo"
        (git_under_am / ".git").mkdir(parents=True)
        self.assertFalse(_is_noise_workspace(str(git_under_am)))

        transcript = self.root / "agy" / "conv-ws" / ".system_generated" / "logs" / "transcript_full.jsonl"
        transcript.parent.mkdir(parents=True)
        records = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-11-01T00:00:00Z", "content": "修 bug"},
            {"type": "PLANNER_RESPONSE", "content": "读 skill", "tool_calls": [{"name": "read_file", "args": {"Path": str(self.root / ".gemini/config/skills/x/SKILL.md")}}]},
            {"type": "PLANNER_RESPONSE", "content": "查主工程", "tool_calls": [{"name": "read_file", "args": {"Path": "/Users/demo/workspace/code/main-app/src/a.py"}}]},
            {"type": "PLANNER_RESPONSE", "content": "跑测试", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "cd /Users/demo/workspace/code/main-app && pytest"}}]},
            {"type": "PLANNER_RESPONSE", "content": "看文档", "tool_calls": [{"name": "read_file", "args": {"Path": "/Users/demo/workspace/doc/ref-doc/guide.md"}}]},
            {"type": "PLANNER_RESPONSE", "content": "末尾误读记忆", "tool_calls": [{"name": "read_file", "args": {"Path": str(self.root / ".trimemory/MEMORY.md")}}]},
            {"type": "PLANNER_RESPONSE", "content": "已修复。"},
        ]
        transcript.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
        adapter = AGYAdapter(self.config)
        session = adapter.parse_session(transcript)
        self.assertEqual(session.workspace, "/Users/demo/workspace/code/main-app")
        self.assertEqual(adapter.find_session_file("agy:conv-ws"), transcript.resolve())
        self.assertEqual(adapter.find_session_file("conv-ws"), transcript.resolve())
        self.assertIsNone(adapter.find_session_file("codex:conv-ws"))
        self.assertIsNone(adapter.find_session_file("../conv-ws"))

        # Fallback to transcript.jsonl when transcript_full.jsonl is absent
        fallback_tx = self.root / "agy" / "conv-fb" / ".system_generated" / "logs" / "transcript.jsonl"
        fallback_tx.parent.mkdir(parents=True)
        fallback_tx.write_text('{"type":"GENERIC"}\n', encoding="utf-8")
        self.assertEqual(adapter.find_session_file("agy:conv-fb"), fallback_tx.resolve())

    def test_agy_preserves_exit_plan_mode_and_substantial_intermediate_steps(self) -> None:
        long_analysis = "详细根因分析：" + ("上下文检查与边界定位。" * 30)
        long_thinking = "推理过程：" + ("验证所有调用链与线程锁语义。" * 30)
        records = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "制定方案"},
            {"type": "PLANNER_RESPONSE", "content": "准备计划", "tool_calls": [{"name": "exit_plan_mode", "args": {"plan": "## 实施计划\n1. 修复锁粒度\n2. 补充回归测试"}}]},
            {"type": "PLANNER_RESPONSE", "content": "方案已提交。"},
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "深度排查"},
            {"type": "PLANNER_RESPONSE", "content": long_analysis, "tool_calls": [{"name": "read_file", "args": {"Path": "/Users/demo/workspace/code/app/a.py"}}]},
            {"type": "PLANNER_RESPONSE", "content": "已完成。"},
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "只含思考"},
            {"type": "PLANNER_RESPONSE", "content": "确认。", "thinking": long_thinking},
        ]
        # Long final reply >= 200 chars is kept verbatim without prepending intermediate steps
        long_final = "完整终稿回复：" + ("详尽结论。" * 60)
        records.extend([
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "长回复"},
            {"type": "PLANNER_RESPONSE", "content": long_analysis, "tool_calls": [{"name": "tool", "args": {}}]},
            {"type": "PLANNER_RESPONSE", "content": long_final},
        ])
        path = self.root / "agy" / "conv-plan" / ".system_generated" / "logs" / "transcript_full.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
        session = AGYAdapter(self.config).parse_session(path)
        self.assertIn("## 实施计划", session.turns[0].assistant_text)
        self.assertIn("方案已提交。", session.turns[0].assistant_text)
        self.assertIn("详细根因分析：", session.turns[1].assistant_text)
        self.assertIn("已完成。", session.turns[1].assistant_text)
        self.assertIn("推理过程：", session.turns[2].assistant_text)
        self.assertIn("确认。", session.turns[2].assistant_text)
        self.assertEqual(session.turns[3].assistant_text, long_final)

    def test_codex_worktree_normalization_metadata_cache_commentary_and_find(self) -> None:
        adapter = CodexAdapter(self.config)
        # 1. Codex worktrees and Documents/Codex without .git -> ""
        wt_file = self.root / "codex/sessions/2026/11/14/rollout-2026-wt1.jsonl"
        wt_file.parent.mkdir(parents=True)
        wt_file.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "wt1", "cwd": str(self.root / ".codex/worktrees/ab12/repo")}}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(adapter.parse_session(wt_file).workspace, "")

        docs_plain = self.root / "Documents/Codex/scratch"
        docs_plain.mkdir(parents=True)
        docs_file = self.root / "codex/sessions/2026/11/14/rollout-2026-docs1.jsonl"
        docs_file.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "docs1", "cwd": str(docs_plain)}}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(adapter.parse_session(docs_file).workspace, "")

        docs_git = self.root / "Documents/Codex/real-repo"
        (docs_git / ".git").mkdir(parents=True)
        docs_git_file = self.root / "codex/sessions/2026/11/14/rollout-2026-docs2.jsonl"
        docs_git_file.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "docs2", "cwd": str(docs_git)}}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(adapter.parse_session(docs_git_file).workspace, str(docs_git))

        # 2. Metadata cache avoids re-reading unchanged JSONL
        cache_file = self.root / "codex/sessions/2026/11/14/rollout-cache.jsonl"
        cache_file.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "cache-1", "cwd": "/project"}}) + "\n",
            encoding="utf-8",
        )
        _metadata(cache_file)
        with patch.object(Path, "open", side_effect=AssertionError("cached _metadata should not open unchanged file")):
            self.assertEqual(_metadata(cache_file)["id"], "cache-1")

        # Mutate size -> cache invalidates and re-reads
        cache_file.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "cache-2", "cwd": "/project"}}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(_metadata(cache_file)["id"], "cache-2")

        # 3. Substantial intermediate commentary preserved when final_answer < 200 chars
        commentary = "阶段性排查结论：" + ("确认配置加载顺序与缓存失效条件。" * 25)
        comm_file = self.root / "codex/archived_sessions/rollout-2026-comm1.jsonl"
        comm_file.parent.mkdir(parents=True)
        comm_lines = [
            {"type": "session_meta", "payload": {"id": "comm1", "cwd": "/project"}},
            {"timestamp": "2026-11-14T00:00:00Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "查一下"}]}},
            {"timestamp": "2026-11-14T00:00:01Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "commentary", "content": [{"type": "output_text", "text": commentary}]}},
            {"timestamp": "2026-11-14T00:00:02Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final_answer", "content": [{"type": "output_text", "text": "已完成。"}]}},
        ]
        comm_file.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in comm_lines), encoding="utf-8")
        parsed_comm = adapter.parse_session(comm_file)
        self.assertIn("阶段性排查结论：", parsed_comm.turns[0].assistant_text)
        self.assertIn("已完成。", parsed_comm.turns[0].assistant_text)

        # 4. find_session_file locates rollout-* files and archived sessions
        self.assertEqual(adapter.find_session_file("codex:comm1"), comm_file.resolve())
        self.assertEqual(adapter.find_session_file("wt1"), wt_file.resolve())
        self.assertIsNone(adapter.find_session_file("agy:comm1"))
        self.assertIsNone(adapter.find_session_file("codex:does-not-exist"))


if __name__ == "__main__":
    unittest.main()

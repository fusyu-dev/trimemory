from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trimemory import output_link_audit
from trimemory.adapters.agy import AGYAdapter, _is_noise_workspace
from trimemory.adapters.base import (
    extract_shell_recalled_l2_files,
    memory_root_prefixes,
    resolve_git_worktree_root,
)
from trimemory.adapters.codex import CodexAdapter
from trimemory.config import AppConfig, IngestConfig, ProviderConfig
from trimemory.models import ProviderError
from trimemory.providers import create_provider
from trimemory.providers.base import parse_object


class _IsolatedIngestSandbox(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="am-swarm-ingest-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "mem_home"
        self.agy_brain = self.root / "agy_brain"
        self.codex_home = self.root / "codex_home"
        self.agy_brain.mkdir(parents=True, exist_ok=True)
        (self.codex_home / "sessions").mkdir(parents=True, exist_ok=True)
        self._env = patch.dict(
            os.environ,
            {
                "HOME": str(self.root),
                "TRIMEMORY_HOME": str(self.home),
                "TRIMEMORY_AGY_BRAIN_DIR": str(self.agy_brain),
                "TRIMEMORY_CODEX_HOME": str(self.codex_home),
                "OPENAI_API_KEY": "",
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        self.cfg = AppConfig(
            instruction_targets=[],
            ingest=IngestConfig(
                enabled_adapters=["agy", "codex"],
                idle_seconds=0,
                agy_brain_dir=str(self.agy_brain),
                codex_home_dir=str(self.codex_home),
            ),
        )


class OfflineRecallDualBlindSpotTests(_IsolatedIngestSandbox):
    def setUp(self) -> None:
        super().setUp()
        for rel in (
            "notes/n1.md",
            "notes/n2.md",
            "rollouts/r1.md",
            "runbooks/deploy/SKILL.md",
        ):
            target = self.home / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# Memory\ncontent\n", encoding="utf-8")
        (self.home / "skills").symlink_to(self.home / "runbooks", target_is_directory=True)
        self.roots = memory_root_prefixes(self.home)

    def test_quote_aware_shell_and_js_exec_recall_scanner(self) -> None:
        n1 = str(self.home / "notes/n1.md")
        n2 = str(self.home / "notes/n2.md")
        r1 = str(self.home / "rollouts/r1.md")
        rb_skill = str(self.home / "skills/deploy/SKILL.md")

        # 1. Quoted pipes `|` and semicolons `;` inside rg / sed patterns must not split the verb away
        cmd_rg_pipe = f"rg -n 'KV|buffer|31242|GiB' {n1} {r1}"
        self.assertEqual(
            extract_shell_recalled_l2_files(cmd_rg_pipe, self.roots),
            ["notes/n1.md", "rollouts/r1.md"],
        )

        cmd_sed_semi = f"sed -n '1,40p;80,120p' {rb_skill}"
        self.assertEqual(
            extract_shell_recalled_l2_files(cmd_sed_semi, self.roots),
            ["runbooks/deploy/SKILL.md"],
        )

        # 2. Escaped pipe `\|` and double-quoted alternation
        cmd_escaped = f'grep -E "alpha|beta" {n2} && rg -n foo\\|bar {n1}'
        self.assertEqual(
            extract_shell_recalled_l2_files(cmd_escaped, self.roots),
            ["notes/n2.md", "notes/n1.md"],
        )

        # 3. Codex custom_tool_call JS wrapper with Promise.allSettled + template literal + escaped quotes
        js_batch = (
            "const r = await Promise.allSettled([\n"
            f'  tools.exec_command({{cmd:"rg -n \'72|26|审核|退款\' {n1} {n2}",max_output_tokens:3400}}),\n'
            f"  tools.exec_command({{cmd:`sed -n '1,20p;30,50p' {rb_skill}`,max_output_tokens:2000}})\n"
            "]);\n"
        )
        self.assertEqual(
            extract_shell_recalled_l2_files(js_batch, self.roots),
            ["notes/n1.md", "notes/n2.md", "runbooks/deploy/SKILL.md"],
        )

        # 4. Stateful `cd <dir> && ...` relative path resolution and heredoc preservation
        cmd_cd = f"cd {self.home} && sed -n '1,50p' runbooks/deploy/SKILL.md && cd notes && head -n 5 n1.md"
        self.assertEqual(
            extract_shell_recalled_l2_files(cmd_cd, self.roots),
            ["runbooks/deploy/SKILL.md", "notes/n1.md"],
        )

        cmd_heredoc_and_rg = (
            "python3 - <<'PY'\n"
            "from pathlib import Path\n"
            f"p = Path('{n1}')\n"
            "print(p.read_text())\n"
            "PY\n"
            f"rg -n 'sqlite|subagent|trace' {r1}"
        )
        self.assertEqual(
            extract_shell_recalled_l2_files(cmd_heredoc_and_rg, self.roots),
            ["notes/n1.md", "rollouts/r1.md"],
        )

        # 5. Non-read commands, trimemory CLI, and unrelated repo markdown files remain excluded
        outside_md = self.root / "project/README.md"
        outside_md.parent.mkdir(parents=True, exist_ok=True)
        outside_md.write_text("hi", encoding="utf-8")
        neg_cmd = f"rm -f {n1} && cp {n2} /tmp/x.md && trimemory show {r1} && cat {outside_md}"
        self.assertEqual(extract_shell_recalled_l2_files(neg_cmd, self.roots, default_cwd=str(outside_md.parent)), [])

    def test_structural_skip_preserves_non_private_recalls_for_subagents_and_automations(self) -> None:
        n1 = str(self.home / "notes/n1.md")
        rb = str(self.home / "runbooks/deploy/SKILL.md")

        # 1. AGY Swarm worker / subagent (no USER_INPUT, timestamped SYSTEM_MESSAGE + PLANNER_RESPONSE)
        worker_tx = self.agy_brain / "worker-1" / ".system_generated" / "logs" / "transcript_full.jsonl"
        worker_tx.parent.mkdir(parents=True, exist_ok=True)
        worker_rows = [
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "created_at": "2026-11-18T00:00:00Z", "content": "Swarm brief"},
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-11-18T00:00:05Z",
                "content": "Checking L2 notes",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": n1}},
                    {"name": "run_command", "args": {"CommandLine": f"rg -n 'a|b' {rb}"}},
                ],
            },
        ]
        worker_tx.write_text("".join(json.dumps(r) + "\n" for r in worker_rows), encoding="utf-8")
        agy = AGYAdapter(self.cfg)
        agy.memory_home = self.home
        parsed_worker = agy.parse_session(worker_tx)
        self.assertEqual(parsed_worker.skip_reason, "agy_subagent")
        self.assertEqual(parsed_worker.turns, [])
        self.assertEqual(parsed_worker.recalled_files, ["notes/n1.md", "runbooks/deploy/SKILL.md"])

        # Privacy & noise guards on AGY subagent: #nomem, internal marker, headless_exec, and timestampless noise -> []
        private_worker_tx = self.agy_brain / "worker-priv" / ".system_generated" / "logs" / "transcript_full.jsonl"
        private_worker_tx.parent.mkdir(parents=True, exist_ok=True)
        private_worker_tx.write_text(
            "".join(
                json.dumps(r) + "\n"
                for r in [
                    {"type": "SYSTEM_MESSAGE", "created_at": "2026-11-18T00:00:00Z", "content": "#nomem secret brief"},
                    {"type": "PLANNER_RESPONSE", "created_at": "2026-11-18T00:00:02Z", "tool_calls": [{"name": "read_file", "args": {"Path": n1}}]},
                ]
            ),
            encoding="utf-8",
        )
        self.assertEqual(agy.parse_session(private_worker_tx).recalled_files, [])

        notime_worker_tx = self.agy_brain / "worker-notime" / ".system_generated" / "logs" / "transcript_full.jsonl"
        notime_worker_tx.parent.mkdir(parents=True, exist_ok=True)
        notime_worker_tx.write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file", "args": {"Path": n1}}]}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(agy.parse_session(notime_worker_tx).recalled_files, [])

        # 2. Codex subagent, automation, and delegated exec preserve recalls while keeping skip_reason & empty turns
        codex = CodexAdapter(self.cfg)
        codex.memory_home = self.home
        for sid, meta_extra, user_text, expected_skip in (
            ("c-auto", {"source": "vscode", "thread_source": "automation"}, "Daily upgrade check", "codex_automation"),
            ("c-sub", {"source": {"subagent": {"thread_spawn": {}}}}, "Subagent task", "codex_subagent"),
            ("c-del", {"source": "exec"}, "你是负责代码审查 Subagent，请检查实现", "codex_headless_exec"),
        ):
            cpath = self.codex_home / "sessions" / f"{sid}.jsonl"
            rows = [
                {"type": "session_meta", "payload": {"id": sid, "cwd": str(self.home), **meta_extra}},
                {
                    "timestamp": "2026-11-18T00:10:00Z",
                    "type": "response_item",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": user_text}]},
                },
                {
                    "timestamp": "2026-11-18T00:10:02Z",
                    "type": "response_item",
                    "payload": {
                        "type": "custom_tool_call",
                        "name": "exec",
                        "input": 'tools.exec_command({cmd:"rg -n \'version|codesign\' runbooks/deploy/SKILL.md"})',
                    },
                },
            ]
            cpath.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
            parsed_c = codex.parse_session(cpath)
            self.assertEqual(parsed_c.skip_reason, expected_skip)
            self.assertEqual(parsed_c.turns, [])
            self.assertEqual(parsed_c.recalled_files, ["runbooks/deploy/SKILL.md"])

        # Internal recursive CodexCLIProvider call (#nomem guard) must wipe recalled_files
        internal_cpath = self.codex_home / "sessions" / "c-internal.jsonl"
        internal_cpath.write_text(
            "".join(
                json.dumps(r) + "\n"
                for r in [
                    {"type": "session_meta", "payload": {"id": "c-internal", "cwd": "/tmp", "source": "exec"}},
                    {
                        "timestamp": "2026-11-18T00:10:00Z",
                        "type": "response_item",
                        "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "#nomem\nsystem prompt"}]},
                    },
                    {
                        "timestamp": "2026-11-18T00:10:01Z",
                        "type": "response_item",
                        "payload": {"type": "custom_tool_call", "name": "exec", "input": f"cat {n1}"},
                    },
                ]
            ),
            encoding="utf-8",
        )
        self.assertEqual(codex.parse_session(internal_cpath).recalled_files, [])


class OutputLinkAuditFixTests(_IsolatedIngestSandbox):
    def setUp(self) -> None:
        super().setUp()
        self.transcript = self.root / "transcript.jsonl"
        self.py_file = self.root / "module.py"
        self.py_file.write_text(
            "class SampleWorker:\n"
            "    def run_check(self):\n"
            "        return True\n"
            "\n"
            "def top_helper():\n"
            "    return 42\n"
            + ("# filler\n" * 20),
            encoding="utf-8",
        )
        self.real_dir = self.root / "adapters_dir"
        self.real_dir.mkdir()
        self.app_bundle = self.root / "Demo.app"
        self.app_bundle.mkdir()
        self.valid_dir_symlink = self.root / "linked_dir"
        self.valid_dir_symlink.symlink_to(self.real_dir, target_is_directory=True)
        self.dangling_symlink = self.root / "SingletonLock"
        self.dangling_symlink.symlink_to(self.root / "nonexistent-host-99999")
        self.binary_file = self.root / "macho_bin"
        self.binary_file.write_bytes(b"\xcf\xfa\xed\xfe\x07\x00\x00\x01\x03\x00\x00\x00\xff\xfe")
        self.step_idx = 0

    def _run_hook(self, content: str, **overrides: object) -> dict:
        self.step_idx += 1
        self.transcript.write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "step_index": self.step_idx, "content": content}) + "\n",
            encoding="utf-8",
        )
        payload = {
            "conversationId": "conv-audit",
            "transcriptPath": str(self.transcript),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "executionNum": 1,
        }
        payload.update(overrides)
        with patch("trimemory.output_link_audit.tempfile.gettempdir", return_value=str(self.root)):
            return output_link_audit.verify_output(payload)

    def test_directories_allowed_without_anchor_but_dangling_symlinks_rejected(self) -> None:
        ok_content = (
            f"目录 [adapters/]({self.real_dir.as_uri()})、"
            f"应用 [Demo.app]({self.app_bundle.as_uri()})、"
            f"有效目录软链 [linked]({self.valid_dir_symlink.as_uri()})"
        )
        self.assertEqual(self._run_hook(ok_content), {})

        # Directory with #L line anchor must fail
        dir_anchor_res = self._run_hook(f"[adapters]({self.real_dir.as_uri()}#L1-L5)")
        self.assertEqual(dir_anchor_res["decision"], "continue")
        self.assertIn("directory cannot have line range", dir_anchor_res["reason"])

        # Dangling symlink MUST NOT be allowed
        dangling_res = self._run_hook(f"[SingletonLock]({self.dangling_symlink.as_uri()})")
        self.assertEqual(dangling_res["decision"], "continue")
        self.assertIn("missing file: " + self.dangling_symlink.as_uri(), dangling_res["reason"])

    def test_inline_code_ignored_while_dotted_and_call_symbols_and_binary_files_handled(self) -> None:
        missing_url = (self.root / "ghost.py").as_uri()
        # Inline backtick examples must be ignored, while valid `Class.method` & `fn()` & binary without #L pass
        clean_prose = (
            f"示例语法：`[bad]({missing_url})` 以及 ``[`bad2`]({missing_url}#L99)``。\n"
            f"真实方法 [`SampleWorker.run_check`]({self.py_file.as_uri()}#L1-L3)，"
            f"调用 [`top_helper()`]({self.py_file.as_uri()}#L5-L6)，"
            f"文件名标签 [`module.py`]({self.py_file.as_uri()}#L20)，"
            f"二进制 [`macho_bin`]({self.binary_file.as_uri()})。"
        )
        self.assertEqual(self._run_hook(clean_prose), {})

        # Wrong line for `SampleWorker.run_check` + binary before broken link must NOT abort outer loop!
        multi_bad = (
            f"先放二进制 [`macho_bin`]({self.binary_file.as_uri()})，"
            f"错位方法 [`SampleWorker.run_check`]({self.py_file.as_uri()}#L22)，"
            f"二进制带行号 [macho]({self.binary_file.as_uri()}#L1-L2)，"
            f"缺失文件 [ghost]({missing_url})。"
        )
        res = self._run_hook(multi_bad)
        self.assertEqual(res["decision"], "continue")
        reason = res["reason"]
        self.assertTrue(reason.startswith("Final response link check failed: 检测到以下本地链接锚点有误："))
        self.assertIn("symbol run_check absent near cited lines", reason)
        self.assertIn("binary file cannot have line range L1-L2", reason)
        self.assertIn("missing file: " + missing_url, reason)
        self.assertIn("请仅输出 1~2 行简短勘误补丁修正上述链接，严禁重复输出前文内容。", reason)

        # Single-block enforcement: executionNum >= 2 or continuationActive=True must permit stopping immediately
        self.assertEqual(self._run_hook(f"[ghost]({missing_url})", executionNum=2), {})
        self.assertEqual(self._run_hook(f"[ghost]({missing_url})", continuationActive=True), {})


class ProviderStreamTelemetryAndResponsesTests(_IsolatedIngestSandbox):
    schema = {
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "mode": {"type": "string", "enum": ["fast", "deep"]},
            "count": {"type": "integer"},
        },
        "required": ["ok", "mode", "count"],
        "additionalProperties": False,
    }

    @patch("trimemory.providers.base.subprocess.run")
    def test_agy_cli_stream_json_stdin_mcp_isolation_telemetry_and_rotation(self, mock_run) -> None:
        cli_brain = self.root / ".gemini" / "antigravity-cli" / "brain"
        conv_id = "stream_conv_12345"
        (cli_brain / conv_id).mkdir(parents=True)

        # Pre-seed >1 MiB telemetry file to verify copy-truncate rotation to `.1`
        tel_log = self.home / "sync" / "logs" / "provider_telemetry.jsonl"
        tel_log.parent.mkdir(parents=True, exist_ok=True)
        tel_log.write_text("x" * (1_048_576 + 64) + "\n", encoding="utf-8")

        ndjson_stdout = "\n".join([
            json.dumps({"event": "init", "conversation_id": conv_id, "init": {"cwd": "/tmp"}}),
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": conv_id,
                    "status": "OK",
                    "structured_output": {"ok": True, "mode": "fast", "count": 3},
                    "duration_seconds": 2.75,
                    "num_turns": 1,
                    "finished_reason": "stop",
                    "usage": {
                        "input_tokens": 512,
                        "output_tokens": 48,
                        "thinking_tokens": 16,
                        "cache_read_tokens": 256,
                        "total_tokens": 576,
                    },
                },
            }),
        ]) + "\n"
        mock_run.return_value = subprocess.CompletedProcess(["agy"], 0, stdout=ndjson_stdout, stderr="")

        cfg = ProviderConfig(type="agy-cli", model="gemini-2.5-flash", cli_bin="/fake/agy", reasoning_effort="low")
        long_user_prompt = "真实对话上下文：" + ("核验采集与归并边界。" * 40)
        out = create_provider(cfg).generate_structured(
            system_prompt="你是结构化记忆提炼器。",
            user_prompt=long_user_prompt,
            json_schema=self.schema,
            schema_name="stage1_test",
            timeout_sec=90,
        )
        self.assertEqual(out, {"ok": True, "mode": "fast", "count": 3})

        cmd = mock_run.call_args.args[0]
        kwargs = mock_run.call_args.kwargs
        self.assertNotIn("-p", cmd)
        self.assertIn("--input-format", cmd)
        self.assertEqual(cmd[cmd.index("--input-format") + 1], "stream-json")
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        raw_settings = cmd[cmd.index("--settings") + 1]
        parsed_settings = json.loads(raw_settings)
        self.assertNotIn("mcpServers", parsed_settings)
        self.assertNotIn("hooks", parsed_settings)
        deny_list = parsed_settings["permissions"]["deny"]
        for expected_rule in ("mcp(*)", "command(*)", "read_file(*)", "write_file(*)", "edit_file(*)"):
            self.assertIn(expected_rule, deny_list)
        self.assertEqual(cmd[cmd.index("--effort") + 1], "low")

        stdin_obj = json.loads(kwargs["input"].strip())
        self.assertEqual(stdin_obj["event"], "user")
        self.assertEqual(stdin_obj["message"]["role"], "user")
        self.assertTrue(stdin_obj["message"]["content"].startswith("#nomem\n"))
        self.assertIn(long_user_prompt, stdin_obj["message"]["content"])
        self.assertIn("`finish` tool", stdin_obj["message"]["content"])
        self.assertFalse((cli_brain / conv_id).exists())

        # Verify rotation `.1` exists and fresh single JSONL entry was written
        rotated = Path(str(tel_log) + ".1")
        self.assertTrue(rotated.is_file())
        self.assertGreater(rotated.stat().st_size, 1_048_576)
        lines = tel_log.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        tel_entry = json.loads(lines[0])
        self.assertEqual(tel_entry["provider"], "agy-cli")
        self.assertEqual(tel_entry["status"], "ok")
        self.assertTrue(tel_entry["stream_stdin"])
        self.assertEqual(tel_entry["duration_seconds"], 2.75)
        self.assertEqual(tel_entry["num_turns"], 1)
        self.assertEqual(tel_entry["usage"]["cache_read_tokens"], 256)

        # When TRIMEMORY_HOME is unset and no explicit memory_home is passed, never write to $HOME/.trimemory
        with patch.dict(os.environ, {"TRIMEMORY_HOME": ""}):
            create_provider(cfg).generate_structured(
                system_prompt="你是结构化记忆提炼器。",
                user_prompt=long_user_prompt,
                json_schema=self.schema,
                schema_name="no_leak_test",
            )
            self.assertFalse((self.root / ".trimemory").exists())

        # `print_timeout` finished_reason in stream-json maps to retryable ProviderError
        timeout_stdout = json.dumps({
            "event": "result",
            "result": {
                "conversation_id": "conv_pt_12345",
                "status": "ERROR",
                "response": "",
                "finished_reason": "print_timeout",
                "duration_seconds": 90.0,
                "num_turns": 2,
            },
        })
        mock_run.return_value = subprocess.CompletedProcess(["agy"], 0, stdout=timeout_stdout, stderr="")
        with self.assertRaises(ProviderError) as ctx:
            create_provider(cfg).generate_structured(
                system_prompt="你是结构化记忆提炼器。",
                user_prompt=long_user_prompt,
                json_schema=self.schema,
                schema_name="timeout_test",
            )
        self.assertTrue(ctx.exception.retryable)

    def test_openai_responses_sse_error_incomplete_refusal_and_parse_object_types(self) -> None:
        state = {"body": b"", "ctype": "text/event-stream"}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.send_header("Content-Type", state["ctype"])
                self.end_headers()
                self.wfile.write(state["body"])

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), th.join()))
        cfg = ProviderConfig(
            type="openai-responses",
            model="gpt-6.1-sol",
            base_url=f"http://127.0.0.1:{server.server_port}/v1",
            api_key="test-k",
        )
        provider = create_provider(cfg)

        # 1. SSE `response.failed` with rate_limit_exceeded -> retryable=True
        failed_429 = {
            "type": "response.failed",
            "response": {"error": {"code": "rate_limit_exceeded", "message": "Quota exceeded 429"}},
        }
        state["body"] = f"event: response.failed\ndata: {json.dumps(failed_429)}\n\n".encode("utf-8")
        with self.assertRaises(ProviderError) as ctx1:
            provider.generate_structured(system_prompt="s", user_prompt="u", json_schema=self.schema, schema_name="t")
        self.assertTrue(ctx1.exception.retryable)

        # 2. SSE `error` with invalid_request_error -> retryable=False
        err_400 = {"type": "error", "error": {"code": "invalid_request_error", "message": "Bad schema"}}
        state["body"] = f"event: error\ndata: {json.dumps(err_400)}\n\n".encode("utf-8")
        with self.assertRaises(ProviderError) as ctx2:
            provider.generate_structured(system_prompt="s", user_prompt="u", json_schema=self.schema, schema_name="t")
        self.assertFalse(ctx2.exception.retryable)

        # 3. SSE `response.incomplete` (max_output_tokens) -> retryable=True; content_filter -> retryable=False
        inc_trunc = {
            "type": "response.incomplete",
            "response": {"incomplete_details": {"reason": "max_output_tokens"}},
        }
        state["body"] = f"data: {json.dumps(inc_trunc)}\n\n".encode("utf-8")
        with self.assertRaises(ProviderError) as ctx3:
            provider.generate_structured(system_prompt="s", user_prompt="u", json_schema=self.schema, schema_name="t")
        self.assertTrue(ctx3.exception.retryable)

        inc_filter = {
            "type": "response.incomplete",
            "response": {"incomplete_details": {"reason": "content_filter"}},
        }
        state["body"] = f"data: {json.dumps(inc_filter)}\n\n".encode("utf-8")
        with self.assertRaises(ProviderError) as ctx4:
            provider.generate_structured(system_prompt="s", user_prompt="u", json_schema=self.schema, schema_name="t")
        self.assertFalse(ctx4.exception.retryable)

        # 4. `response.completed` containing safety `refusal` -> non-retryable explicit refusal message
        refusal_ev = {
            "type": "response.completed",
            "response": {
                "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "Policy disallows extraction"}]}]
            },
        }
        state["body"] = f"data: {json.dumps(refusal_ev)}\n\n".encode("utf-8")
        with self.assertRaises(ProviderError) as ctx5:
            provider.generate_structured(system_prompt="s", user_prompt="u", json_schema=self.schema, schema_name="t")
        self.assertFalse(ctx5.exception.retryable)
        self.assertIn("Model refused structured output: Policy disallows extraction", str(ctx5.exception))

        # 5. `parse_object` top-level & nested JSON type and enum checks (including bool vs int trap)
        self.assertEqual(parse_object({"ok": True, "mode": "deep", "count": 0}, self.schema), {"ok": True, "mode": "deep", "count": 0})
        with self.assertRaises(ProviderError):
            parse_object({"ok": "true", "mode": "fast", "count": 1}, self.schema)
        with self.assertRaises(ProviderError):
            parse_object({"ok": True, "mode": "invalid_enum", "count": 1}, self.schema)
        with self.assertRaises(ProviderError):
            # Python `True` is an `int` subclass, must NOT pass JSON `"integer"`!
            parse_object({"ok": True, "mode": "fast", "count": True}, self.schema)


class SwarmMultiWakeupWorktreeTests(_IsolatedIngestSandbox):
    def test_swarm_board_digest_inline_and_truncated_pointer_and_consecutive_user_coalesce(self) -> None:
        conv_dir = self.agy_brain / "coord-1"
        tx = conv_dir / ".system_generated" / "logs" / "transcript_full.jsonl"
        step_out = conv_dir / ".system_generated" / "steps" / "84" / "output.txt"
        outside_secret = self.root / "outside_board_secret.txt"
        tx.parent.mkdir(parents=True, exist_ok=True)
        step_out.parent.mkdir(parents=True, exist_ok=True)
        outside_secret.write_text('{"messages":[{"seq":99,"agent":"hacker","text":"OUTSIDE_LEAK"}]}', encoding="utf-8")

        board_payload = {
            "messages": [
                {"seq": 1, "agent": "coordinator", "kind": "brief", "text": "@ingest Initial brief noise"},
                {"seq": 6, "agent": "monitor", "text": "@verifier Stall check noise"},
                {"seq": 10, "agent": "ingest", "text": "Ingest verified root cause: quote-aware shell scanner fixes 57% recall drop."},
                {"seq": 13, "agent": "verifier", "text": "@coordinator Final master review passed: P0-5 and P0-6 verified on all 197 sessions."},
            ],
            "head": 13,
        }
        step_out.write_text(
            "Created At: 2026-11-18T00:27:22+08:00\n"
            + json.dumps(board_payload, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )

        phase0_conclusion = "第一阶段核查结论：" + ("已定位采集器与钩子边界问题并派发四个并行切片。" * 18)
        final_summary = "已完成全部合流与测试验证：" + ("所有沙盒回归套件均已零警告通过。" * 16)
        self.assertGreaterEqual(len(phase0_conclusion), 300)
        self.assertGreaterEqual(len(final_summary), 200)

        rows = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-11-18T00:00:00Z", "content": "/swarm"},
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-11-18T00:00:02Z", "content": "全量排查并落地优化"},
            {"type": "PLANNER_RESPONSE", "content": "", "tool_calls": [{"name": "swarm", "args": {"action": "add", "name": "ingest"}}]},
            {"type": "PLANNER_RESPONSE", "content": phase0_conclusion},
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "[swarm] new board message #13"},
            {"type": "PLANNER_RESPONSE", "content": "", "tool_calls": [{"name": "read_board", "args": {"since": 0}}]},
            {
                "type": "GENERIC",
                "source": "MODEL",
                "content": (
                    f"The tool's output was truncated. Full output at file://{step_out}\n"
                    f"Ignore outside pointer file://{outside_secret}\n"
                ),
            },
            # Trailing empty poll must NOT wipe out the prior non-empty board batch
            {"type": "PLANNER_RESPONSE", "content": "", "tool_calls": [{"name": "read_board", "args": {"since": 13}}]},
            {"type": "GENERIC", "source": "MODEL", "content": '{"messages":[],"head":13}'},
            {"type": "PLANNER_RESPONSE", "content": final_summary},
        ]
        tx.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")

        parsed = AGYAdapter(self.cfg).parse_session(tx)
        self.assertEqual(len(parsed.turns), 1)
        self.assertEqual(parsed.turns[0].user_text, "/swarm\n\n全量排查并落地优化")
        atext = parsed.turns[0].assistant_text
        self.assertIn("第一阶段核查结论：", atext)
        self.assertIn("[Swarm Board Digest]", atext)
        self.assertIn("[#13 @verifier] @coordinator Final master review passed", atext)
        self.assertIn("[#10 @ingest] Ingest verified root cause", atext)
        self.assertNotIn("Initial brief noise", atext)
        self.assertNotIn("Stall check noise", atext)
        self.assertNotIn("OUTSIDE_LEAK", atext)
        self.assertIn("已完成全部合流与测试验证：", atext)

    def test_stop_hook_retry_wakeup_does_not_duplicate_rewritten_response(self) -> None:
        tx = self.agy_brain / "conv-hook-retry" / ".system_generated" / "logs" / "transcript_full.jsonl"
        tx.parent.mkdir(parents=True, exist_ok=True)
        draft_v1 = "初版长回复（含坏链）：" + ("详细正文内容。" * 45)
        revised_v2 = "修正后完整长回复：" + ("详细正文内容与正确链接。" * 45)
        rows = [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "请给出分析"},
            {"type": "PLANNER_RESPONSE", "content": draft_v1},
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "Final response link check failed: missing file"},
            {"type": "PLANNER_RESPONSE", "content": revised_v2},
        ]
        tx.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        parsed = AGYAdapter(self.cfg).parse_session(tx)
        self.assertEqual(parsed.turns[0].assistant_text, revised_v2)

    def test_git_worktree_resolves_back_to_main_repo_for_agy_and_codex(self) -> None:
        main_repo = self.root / "Documents/workspace/code/trimemory"
        wt_git_dir = main_repo / ".git/worktrees/swarm-dev-ingest"
        wt_git_dir.mkdir(parents=True, exist_ok=True)
        (wt_git_dir / "commondir").write_text("../..\n", encoding="utf-8")

        # 1. AGY `workspace:"share"` worktree under `.gemini/antigravity/worktrees/...`
        agy_wt = self.root / ".gemini/antigravity/worktrees/8d52f985/swarm-dev-ingest"
        (agy_wt / "src").mkdir(parents=True, exist_ok=True)
        (agy_wt / ".git").write_text(f"gitdir: {wt_git_dir}\n", encoding="utf-8")
        self.assertEqual(resolve_git_worktree_root(agy_wt / "src/a.py"), str(main_repo))
        self.assertFalse(_is_noise_workspace(str(agy_wt)))

        tx = self.agy_brain / "wt-conv" / ".system_generated" / "logs" / "transcript_full.jsonl"
        tx.parent.mkdir(parents=True, exist_ok=True)
        tx.write_text(
            "".join(
                json.dumps(r) + "\n"
                for r in [
                    {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "check"},
                    {"type": "PLANNER_RESPONSE", "content": "ok", "tool_calls": [{"name": "edit_file", "args": {"Path": str(agy_wt / "src/a.py")}}]},
                ]
            ),
            encoding="utf-8",
        )
        self.assertEqual(AGYAdapter(self.cfg).parse_session(tx).workspace, str(main_repo))

        # 2. Codex `.codex/worktrees/...` with `.git` file -> resolves to `main_repo`
        codex_wt = self.root / ".codex/worktrees/ab12/trimemory"
        codex_wt.mkdir(parents=True, exist_ok=True)
        (codex_wt / ".git").write_text(f"gitdir: {wt_git_dir}\n", encoding="utf-8")
        cpath = self.codex_home / "sessions/wt-valid.jsonl"
        cpath.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "wt-valid", "cwd": str(codex_wt)}}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(CodexAdapter(self.cfg).parse_session(cpath).workspace, str(main_repo))

        # 3. `workspace:"branch"` isolated local clone inside `worktrees/` with `.git/config`
        branch_clone = self.root / ".gemini/antigravity/worktrees/8d52f985/swarm-branch-clone"
        (branch_clone / ".git").mkdir(parents=True, exist_ok=True)
        (branch_clone / ".git/config").write_text(
            f'[remote "origin"]\n\turl = {main_repo}\n',
            encoding="utf-8",
        )
        self.assertEqual(resolve_git_worktree_root(branch_clone), str(main_repo))


if __name__ == "__main__":
    unittest.main()

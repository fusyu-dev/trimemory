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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trimemory.adapters import AGYAdapter, CodexAdapter, get_adapter, has_nomem_in_text, list_adapters, render_turns_with_budget, sanitize_secrets
from trimemory.config import AppConfig, IngestConfig, ProviderConfig
from trimemory.models import CanonicalSession, CanonicalTurn, MemoryRecord, ProviderError
from trimemory.providers import create_provider
from trimemory.strategies import get_strategy
from trimemory.strategies.three_tier import CONSOLIDATION_SCHEMA, STAGE1_SCHEMA, section_bullets


class SandboxTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="trimemory-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.environment = patch.dict(os.environ, {
            "HOME": str(self.root),
            "TRIMEMORY_HOME": str(self.root / "memory"),
            "TRIMEMORY_AGY_BRAIN_DIR": str(self.root / "agy"),
            "TRIMEMORY_CODEX_HOME": str(self.root / "codex"),
            "OPENAI_API_KEY": "",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.config = AppConfig(ingest=IngestConfig(agy_brain_dir=str(self.root / "agy"), codex_home_dir=str(self.root / "codex")))

    def write_lines(self, path, records):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records), encoding="utf-8")
        return path

    def agy_file(self, conv, records, filename="transcript_full.jsonl"):
        return self.write_lines(self.root / "agy" / conv / ".system_generated" / "logs" / filename, records)

    def codex_file(self, session_id, *, source="cli", originator="codex_cli_rs", thread_source=None, records=(), archived=False):
        parent = self.root / "codex" / ("archived_sessions" if archived else "sessions/2026/11/07")
        payload = {"id": session_id, "cwd": "/project", "source": source, "originator": originator}
        if thread_source is not None:
            payload["thread_source"] = thread_source
        meta = {"type": "session_meta", "payload": payload}
        return self.write_lines(parent / (session_id + ".jsonl"), [meta] + list(records))


def codex_message(role, text, *, phase=None, timestamp="2026-11-07T00:00:00Z", content=None):
    item_type = "input_text" if role == "user" else "output_text"
    payload = {"type": "message", "role": role, "content": content if content is not None else [{"type": item_type, "text": text}]}
    if phase:
        payload["phase"] = phase
    return {"timestamp": timestamp, "type": "response_item", "payload": payload}


class AdapterTests(SandboxTest):
    def test_sanitize_and_nomem_code_boundaries(self):
        clean = sanitize_secrets("Bearer abc.DEF sk-abc_123 api_key=secret123 token='tok' password=pass secret:abc data:image/png;base64,YWJjZA==")
        for secret in ("abc.DEF", "sk-abc_123", "secret123", "'tok'", "pass ", ":abc", "YWJjZA=="):
            self.assertNotIn(secret, clean)
        self.assertIn("Bearer [REDACTED]", clean)
        self.assertNotIn("jsonsecret", sanitize_secrets('{"api_key": "jsonsecret"}'))
        self.assertNotIn("secret with spaces", sanitize_secrets('OPENAI_API_KEY="secret with spaces"'))
        self.assertFalse(has_nomem_in_text("`#nomem`\n```python\n#no-memory\n```\n~~~\n#nomemory\n~~~"))
        for token in ("#nomem", "#NOMEMORY", "#no-mem", "#no-memory"):
            self.assertTrue(has_nomem_in_text("不要记录 " + token + "。"))
        self.assertFalse(has_nomem_in_text("#nomemory_suffix prefix#nomem"))
        self.assertFalse(has_nomem_in_text("请查看 https://example.com/#nomem"))
        self.assertTrue(has_nomem_in_text("https://example.com/#nomem 这条消息 #nomem"))

    def test_budget_preserves_first_recent_complete_and_oversized_tail(self):
        turns = [CanonicalTurn("首条", "起点"), CanonicalTurn("中间" * 100, "无需保留"), CanonicalTurn("末轮", "验证通过")]
        rendered = render_turns_with_budget(turns, 55)
        self.assertLessEqual(len(rendered), 55)
        self.assertIn("首条", rendered)
        self.assertIn("验证通过", rendered)
        self.assertNotIn("无需保留", rendered)
        rendered = render_turns_with_budget([CanonicalTurn("头" * 200, "首轮结论"), CanonicalTurn("尾" * 200, "最终验证通过")], 120)
        self.assertLessEqual(len(rendered), 120)
        self.assertIn("首轮结论", rendered)
        self.assertIn("最终验证通过", rendered)
        self.assertIn("[中段因预算省略；保留首尾]", rendered)
        self.assertEqual(render_turns_with_budget(turns, 0), "")

    def test_agy_realistic_discovery_parse_and_unignore(self):
        records = [
            {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-01-01T00:00:00Z", "content": "<context>noise</context><USER_REQUEST>旧指令 #nomem</USER_REQUEST>"},
            {"type": "PLANNER_RESPONSE", "content": "过渡", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "cd /Users/me/workspace/code/demo && ls"}}]},
            {"type": "PLANNER_RESPONSE", "content": "最终答复"},
            {"type": "USER_INPUT", "created_at": "2026-11-01T00:00:00Z", "content": "解释 `#nomem`"},
            {"type": "PLANNER_RESPONSE", "content": "只有带工具调用的备选", "tool_calls": [{"name": "tool", "args": {}}]},
        ]
        path = self.agy_file("conv-1", records)
        self.agy_file("conv-2", [{"type": "GENERIC"}], "transcript.jsonl")
        adapter = AGYAdapter(self.config)
        self.assertEqual([x[0] for x in adapter.discover_files()], ["agy:conv-1", "agy:conv-2"])
        session = adapter.parse_session(path, unignored_at=1780000000)
        self.assertEqual(session.raw_session_id, "conv-1")
        self.assertEqual(session.workspace, "/Users/me/workspace/code/demo")
        self.assertEqual(session.turns[0].user_text, "旧指令 #nomem")
        self.assertEqual([t.assistant_text for t in session.turns], ["最终答复", "只有带工具调用的备选"])
        self.assertFalse(session.has_nomem)
        self.assertTrue(adapter.parse_session(path).has_nomem)
        self.assertEqual(adapter.parse_session(self.root / "agy/conv-2/.system_generated/logs/transcript.jsonl").skip_reason, "agy_subagent")

    def test_agy_internal_root_and_missing_timestamp_privacy(self):
        internal = self.root / ".gemini/antigravity-cli/brain/conv/.system_generated/logs/transcript_full.jsonl"
        self.write_lines(internal, [{"type": "USER_INPUT", "content": "#nomem"}])
        os.environ["TRIMEMORY_AGY_BRAIN_DIR"] = str(self.root / ".gemini/antigravity-cli/brain")
        adapter = AGYAdapter(self.config)
        self.assertEqual(adapter.discover_files(), [])
        self.assertEqual(adapter.parse_session(internal).skip_reason, "agy_headless_exec")
        path = self.agy_file("missing-time", [{"type": "USER_INPUT", "content": "#nomem"}])
        self.assertTrue(adapter.parse_session(path, unignored_at=9999999999).has_nomem)

    def test_agy_rejects_cli_brain_symlink(self):
        target = self.root / "brain-target"
        target.mkdir()
        link = self.root / ".gemini/antigravity-cli/brain"
        link.parent.mkdir(parents=True)
        link.symlink_to(target, target_is_directory=True)
        path = link / "conv/.system_generated/logs/transcript_full.jsonl"
        self.write_lines(path, [{"type": "USER_INPUT", "content": "private"}])
        os.environ["TRIMEMORY_AGY_BRAIN_DIR"] = str(link)
        adapter = AGYAdapter(self.config)
        self.assertEqual(adapter.discover_files(), [])
        self.assertEqual(adapter.parse_session(path).skip_reason, "agy_headless_exec")

    def test_codex_discovery_filter_boilerplate_and_final_preference(self):
        items = [
            codex_message("user", '<external_codex_apps_open_page>{"page_id":null}</external_codex_apps_open_page>'),
            codex_message("user", '<external_codex_apps_selected_page_part_1_of_1>Companion Page snapshot</external_codex_apps_selected_page_part_1_of_1>'),
            codex_message("user", "", content=[{"type": "input_text", "text": "<environment_context>#nomem</environment_context>"}, {"type": "input_text", "text": "实际问题"}]),
            codex_message("assistant", "分析", phase="analysis"),
            codex_message("assistant", "最终答复", phase="final_answer"),
            codex_message("assistant", "后续分析", phase="analysis"),
            codex_message("user", "下一题 #no-memory", timestamp="2026-11-07T01:00:00Z"),
            codex_message("assistant", "无 phase 的答复"),
        ]
        path = self.codex_file("regular", source="vscode", records=items)
        archived = self.codex_file("archived", archived=True)
        sub = self.codex_file("sub", source={"subagent": {"thread_spawn": {}}})
        auto = self.codex_file("auto", source="vscode", thread_source="automation", records=[codex_message("user", "Automation: daily check")])
        headless = self.codex_file("headless", source="exec")
        by_origin = self.codex_file("origin", originator="codex_exec")
        adapter = CodexAdapter(self.config)
        self.assertEqual({x[0] for x in adapter.discover_files()}, {"codex:regular", "codex:archived", "codex:sub", "codex:auto", "codex:headless", "codex:origin"})
        session = adapter.parse_session(path)
        self.assertEqual(session.workspace, "/project")
        self.assertEqual([t.user_text for t in session.turns], ["实际问题", "下一题 #no-memory"])
        self.assertEqual([t.assistant_text for t in session.turns], ["最终答复", "无 phase 的答复"])
        self.assertTrue(session.has_nomem)
        self.assertFalse(adapter.parse_session(path, unignored_at=1794016800).has_nomem)
        self.assertEqual(adapter.parse_session(sub).skip_reason, "codex_subagent")
        self.assertEqual(adapter.parse_session(auto).skip_reason, "codex_automation")
        self.assertIsNone(adapter.parse_session(headless).skip_reason)
        self.assertIsNone(adapter.parse_session(by_origin).skip_reason)
        self.assertEqual(adapter.parse_session(archived).session_key, "codex:archived")
        self.assertEqual(list_adapters(), ["agy", "codex"])
        self.assertIsInstance(get_adapter("codex", self.config), CodexAdapter)

    def test_codex_duplicate_id_keeps_newest_file(self):
        old = self.codex_file("duplicate", archived=True)
        new = self.codex_file("duplicate")
        os.utime(old, (100, 100))
        os.utime(new, (200, 200))
        self.assertEqual(CodexAdapter(self.config).discover_files(), [("codex:duplicate", new.resolve(), 200.0)])

    def test_codex_exec_keeps_humans_and_filters_delegated_first_prompt(self):
        human = self.codex_file("human-exec", source="exec", records=[codex_message("user", "请分析这个项目"), codex_message("assistant", "结果")])
        delegated = self.codex_file("delegate", source="exec", records=[
            codex_message("user", "", content=[{"type": "input_text", "text": "<environment_context>meta</environment_context>"}]),
            codex_message("user", "你是负责代码设计与实现的工程 Subagent。"), codex_message("assistant", "结果")])
        origin = self.codex_file("origin-delegate", originator="codex_exec", records=[codex_message("user", "架构审查 Subagent")])
        later = self.codex_file("later", source="exec", records=[codex_message("user", "普通任务"), codex_message("user", "这里引用架构审查 Subagent")])
        adapter = CodexAdapter(self.config)
        self.assertEqual(adapter.parse_session(human).turns[0].user_text, "请分析这个项目")
        self.assertEqual(adapter.parse_session(delegated).skip_reason, "codex_headless_exec")
        self.assertEqual(adapter.parse_session(origin).skip_reason, "codex_headless_exec")
        self.assertIsNone(adapter.parse_session(later).skip_reason)
        self.config.ingest.exclude_all_codex_exec = True
        self.assertEqual(adapter.parse_session(human).skip_reason, "codex_headless_exec")
        configured = IngestConfig.from_dict({"exclude_all_codex_exec": False, "codex_delegated_markers": ["自定义委派"]})
        self.assertEqual(configured.codex_delegated_markers, ["自定义委派"])
        self.assertFalse(configured.exclude_all_codex_exec)

    def test_codex_exec_ignores_host_instructions_before_delegated_prompt(self):
        boilerplate = '# AGENTS.md instructions for /tmp/project\n\n<INSTRUCTIONS>规则</INSTRUCTIONS>'
        delegated = self.codex_file("injected-delegate", source="exec", records=[
            codex_message("user", boilerplate), codex_message("user", "你是负责代码设计与实现的工程 Subagent")])
        human = self.codex_file("injected-human", source="exec", records=[
            codex_message("user", "<INSTRUCTIONS>主机规则</INSTRUCTIONS>"),
            codex_message("user", "普通真人任务")])
        adapter = CodexAdapter(self.config)
        self.assertEqual(adapter.parse_session(delegated).skip_reason, "codex_headless_exec")
        self.assertEqual([turn.user_text for turn in adapter.parse_session(human).turns], ["普通真人任务"])

    @unittest.skipUnless(os.environ.get("TRIMEMORY_TEST_REAL_TRANSCRIPTS") == "1", "real transcripts explicitly disabled")
    def test_read_only_real_agy_user_and_subagent_if_present(self):
        root = Path.home() / ".gemini/antigravity/brain"
        if not root.is_dir():
            self.skipTest("No local AGY transcript directory")
        adapter = AGYAdapter(self.config)
        found_user = found_sub = False
        for path in root.glob("*/.system_generated/logs/transcript_full.jsonl"):
            try:
                session = adapter.parse_session(path)
            except (OSError, UnicodeError):
                continue
            if session.skip_reason == "agy_subagent":
                found_sub = True
                self.assertFalse(session.turns)
            elif session.turns:
                found_user = True
                self.assertEqual(session.session_key, "agy:" + session.raw_session_id)
            if found_user and found_sub:
                break
        if not found_user or not found_sub:
            self.skipTest("Both real AGY transcript kinds are not available")

    @unittest.skipUnless(os.environ.get("TRIMEMORY_TEST_REAL_TRANSCRIPTS") == "1", "real transcripts explicitly disabled")
    def test_read_only_real_codex_transcripts_if_present(self):
        root = Path.home() / ".codex/sessions"
        if not root.is_dir():
            self.skipTest("No local Codex session directory")
        adapter = CodexAdapter(self.config)
        checked = 0
        for path in root.rglob("*.jsonl"):
            try:
                session = adapter.parse_session(path)
            except (OSError, UnicodeError, ValueError):
                continue
            self.assertEqual(session.session_key, "codex:" + session.raw_session_id)
            self.assertIn(session.skip_reason, (None, "codex_subagent", "codex_automation", "codex_headless_exec"))
            checked += 1
            if checked == 3:
                break
        if not checked:
            self.skipTest("No readable real Codex transcripts")


class HTTPProviderTests(SandboxTest):
    def setUp(self):
        super().setUp()
        self.requests = []
        self.response_body = b""
        self.content_type = "application/json"
        self.status = 200
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                test.requests.append((self.path, dict(self.headers), json.loads(body)))
                self.send_response(test.status)
                self.send_header("Content-Type", test.content_type)
                self.end_headers()
                self.wfile.write(test.response_body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        def close():
            self.server.shutdown()
            self.server.server_close()
            thread.join()
        self.addCleanup(close)
        self.base_url = "http://127.0.0.1:%d/v1/" % self.server.server_port
        self.schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}

    def generate(self, provider_type, **kwargs):
        cfg = ProviderConfig(type=provider_type, model="test-model", base_url=self.base_url, api_key="test-secret", **kwargs)
        return create_provider(cfg).generate_structured(system_prompt="system", user_prompt="user", json_schema=self.schema, schema_name="schema_test")

    def test_responses_path_headers_schema_reasoning_and_output_variants(self):
        self.response_body = json.dumps({"output_text": '{"ok":true}'}).encode()
        self.assertEqual(self.generate("openai-responses", reasoning_effort="high"), {"ok": True})
        path, headers, payload = self.requests[-1]
        self.assertEqual(path, "/v1/responses")
        self.assertEqual(headers["Authorization"], "Bearer test-secret")
        self.assertEqual(payload["instructions"], "system")
        self.assertEqual(payload["input"], [{"role": "user", "content": [{"type": "input_text", "text": "user"}]}])
        self.assertEqual(payload["text"]["format"], {"type": "json_schema", "name": "schema_test", "strict": True, "schema": self.schema})
        self.assertEqual(payload["reasoning"], {"effort": "high"})
        self.response_body = json.dumps({"output": [{"type": "message", "content": [{"type": "output_text", "text": '{"ok":false}'}]}]}).encode()
        self.assertEqual(self.generate("openai-responses"), {"ok": False})

    def test_responses_sse_and_http_failure(self):
        self.content_type = "text/event-stream"
        event = {"type": "response.completed", "response": {"output": [{"content": [{"type": "output_text", "text": '{"ok":true}'}]}]}}
        self.response_body = ("event: response.completed\ndata: " + json.dumps(event) + "\n\ndata: [DONE]\n\n").encode()
        self.assertEqual(self.generate("openai-responses"), {"ok": True})
        self.response_body = b"data: [DONE]\n\n"
        with self.assertRaises(ProviderError):
            self.generate("openai-responses")
        self.status = 503
        with self.assertRaises(ProviderError):
            self.generate("openai-responses")

    def test_chat_strict_relaxed_fences_and_required_fields(self):
        self.response_body = json.dumps({"choices": [{"message": {"content": '{"ok":true}'}}]}).encode()
        self.assertEqual(self.generate("openai-chat"), {"ok": True})
        path, headers, payload = self.requests[-1]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer test-secret")
        self.assertEqual(payload["response_format"], {"type": "json_schema", "json_schema": {"name": "schema_test", "strict": True, "schema": self.schema}})
        self.response_body = json.dumps({"choices": [{"message": {"content": '```json\n{"ok":false}\n```'}}]}).encode()
        self.assertEqual(self.generate("openai-chat", strict_schema=False), {"ok": False})
        relaxed = self.requests[-1][2]
        self.assertEqual(relaxed["response_format"], {"type": "json_object"})
        self.assertIn('"required": ["ok"]', relaxed["messages"][0]["content"])
        self.response_body = json.dumps({"choices": [{"message": {"content": "{}"}}]}).encode()
        with self.assertRaises(ProviderError):
            self.generate("openai-chat", strict_schema=False)


class CLIProviderTests(SandboxTest):
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}

    def generate(self, provider_type):
        cfg = ProviderConfig(type=provider_type, model="mock-model", cli_bin="/fake/" + provider_type)
        return create_provider(cfg).generate_structured(system_prompt="system", user_prompt="user", json_schema=self.schema, schema_name="test", timeout_sec=42)

    @patch("trimemory.providers.base.subprocess.run")
    def test_agy_cli_flags_guards_and_fallback(self, run):
        response = ['log\n{"structured_output":{"ok":true}}\n']
        def fake(command, **kwargs):
            schema_path = Path(command[command.index("--json-schema") + 1])
            self.assertEqual(schema_path, Path(kwargs["cwd"]) / "schema.json")
            self.assertEqual(json.loads(schema_path.read_text()), self.schema)
            return subprocess.CompletedProcess(command, 0, stdout=response[0], stderr="")
        run.side_effect = fake
        self.assertEqual(self.generate("agy-cli"), {"ok": True})
        cmd = run.call_args.args[0]
        kwargs = run.call_args.kwargs
        self.assertIn("--disable-slash-commands", cmd)
        self.assertIn("--sandbox", cmd)
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertEqual(cmd[cmd.index("--print-timeout") + 1], "42s")
        self.assertTrue(cmd[cmd.index("-p") + 1].startswith("#nomem\n"))
        self.assertEqual(kwargs["env"]["TRIMEMORY_INTERNAL"], "1")
        self.assertEqual(kwargs["env"]["AGY_MEMORY_INTERNAL"], "1")
        self.assertNotEqual(kwargs["cwd"], str(Path.home()))
        response[0] = '{"response":"{\\"ok\\":false}"}'
        self.assertEqual(self.generate("agy-cli"), {"ok": False})
        response[0] = '{"structured_output":null,"response":{"ok":true}}'
        self.assertEqual(self.generate("agy-cli"), {"ok": True})

    @patch("trimemory.providers.base.subprocess.run")
    def test_claude_cli_guard_schema_and_output(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, stdout='{"structured_output":{"ok":true}}', stderr="")
        self.assertEqual(self.generate("claude-cli"), {"ok": True})
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[1:4], ["-p", "--output-format", "json"])
        self.assertEqual(json.loads(cmd[cmd.index("--json-schema") + 1]), self.schema)
        self.assertTrue(run.call_args.kwargs["input"].startswith("#nomem\n"))
        self.assertEqual(run.call_args.kwargs["env"]["TRIMEMORY_INTERNAL"], "1")

    @patch("trimemory.providers.base.subprocess.run")
    def test_codex_cli_guard_schema_tempfile_and_output(self, run):
        def fake(command, **kwargs):
            self.assertEqual(command[1:3], ["exec", "--skip-git-repo-check"])
            self.assertEqual(json.loads(Path(command[command.index("--output-schema") + 1]).read_text()), self.schema)
            self.assertTrue(kwargs["input"].startswith("#nomem\n"))
            self.assertEqual(kwargs["env"]["TRIMEMORY_INTERNAL"], "1")
            self.assertEqual(command[-1], "-")
            Path(command[command.index("-o") + 1]).write_text('{"ok":true}')
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        run.side_effect = fake
        self.assertEqual(self.generate("codex-cli"), {"ok": True})

    @patch("trimemory.providers.base.subprocess.run")
    def test_cli_failure_timeout_and_invalid_output(self, run):
        run.return_value = subprocess.CompletedProcess([], 2, stdout="", stderr="private error")
        with self.assertRaises(ProviderError):
            self.generate("agy-cli")
        run.side_effect = subprocess.TimeoutExpired("agy", 42)
        with self.assertRaises(ProviderError):
            self.generate("agy-cli")
        run.side_effect = None
        run.return_value = subprocess.CompletedProcess([], 0, stdout="invalid", stderr="")
        with self.assertRaises(ProviderError):
            self.generate("agy-cli")


class StrategyTests(SandboxTest):
    def test_schema_requests_and_validation(self):
        strategy = get_strategy("three_tier")
        def check(value):
            if isinstance(value, dict):
                if value.get("type") == "object":
                    self.assertIs(value.get("additionalProperties"), False)
                    self.assertEqual(set(value["required"]), set(value["properties"]))
                for child in value.values():
                    check(child)
            elif isinstance(value, list):
                for child in value:
                    check(child)
        check(STAGE1_SCHEMA)
        check(CONSOLIDATION_SCHEMA)
        session = CanonicalSession("codex:id", "codex", "id", "/repo", "/file", 0, [CanonicalTurn("请修复 api_key=topsecret", "已验证")])
        request = strategy.build_stage1_request(session)
        self.assertNotIn("topsecret", request.user_prompt)
        self.assertIn("verified", request.system_prompt)
        active = strategy.build_active_remember_request("立刻记住使用中文", workspace="/repo", existing_l0_summary="旧规则")
        self.assertIn("should_retain=false", active.system_prompt)
        strategy.set_language("zh")
        self.assertIn("验证", strategy.build_stage1_request(session).system_prompt)
        self.assertIn("重复宿主基线且无独立项目事实时 should_retain 为 false", strategy.build_active_remember_request("立刻记住使用中文").system_prompt)
        strategy.set_language("auto")
        self.assertNotIn("enum", active.json_schema["properties"]["should_retain"])
        self.assertEqual(active.json_schema["properties"]["category"]["enum"], ["preference", "tip", "troubleshooting", "note"])
        check(active.json_schema)
        self.assertIn("旧规则", active.user_prompt)
        raw = {"should_retain": True, "category": "preference", "title": "中文", "slug": "Use Chinese!", "rollout_summary": "使用中文", "workspace": "", "tags": [], "extracted_tips": [], "extracted_preferences": ["使用中文"], "superseded_slugs": []}
        parsed = strategy.parse_stage1_result(raw, default_workspace="/repo")
        self.assertEqual((parsed.slug, parsed.workspace), ("use-chinese", ""))
        raw["should_retain"] = "yes"
        with self.assertRaises(ProviderError):
            strategy.parse_stage1_result(raw)

    def test_consolidation_preserves_rules_appends_without_duplicates_and_groups(self):
        strategy = get_strategy("three_tier")
        l0 = "# Memory\n\n## User Profile\n- 原有画像\n\n## User preferences\n- 原有偏好\n\n## General Tips\n- 原有规则一\n- 原有规则二\n\n## What's in Memory\n旧索引\n"
        l1 = "# Task Group: old\n原有经验\n\n# Task Group: kept\n保留内容\n"
        class FakeProvider:
            def generate_structured(self, **kwargs):
                self.kwargs = kwargs
                return {"updated_l0_summary": "# Memory\n\n## User preferences\n- 新偏好\n\n## General Tips\n- 原有规则一\n- 新规则\n\n## What's in Memory\n新索引\n", "updated_l1_handbook": "# Task Group: old\n更新经验\n", "tips_list": ["新规则", "另一规则"], "preferences_list": ["新偏好"], "changelog": "已更新"}
        record = MemoryRecord(id="id1", source_agent="manual", slug="tip", category="tip", title="提示", summary="另一规则")
        for mode in ("batch_daily", "incremental_single"):
            provider = FakeProvider()
            result = strategy.run_consolidation(provider=provider, dirty_records=[record], current_l0_summary=l0, current_l1_handbook=l1, mode=mode)
            self.assertIn("原有画像", result.updated_l0_summary)
            self.assertEqual(section_bullets(result.updated_l0_summary, "General Tips"), ["原有规则一", "原有规则二", "新规则", "另一规则"])
            self.assertEqual(section_bullets(result.updated_l0_summary, "User preferences"), ["原有偏好", "新偏好"])
            self.assertIn("# Task Group: kept\n保留内容", result.updated_l1_handbook)
            self.assertEqual(result.processed_ids, ["id1"])
            self.assertIn(mode, provider.kwargs["user_prompt"])

    def test_consolidation_rejects_empty_documents(self):
        class BadProvider:
            def generate_structured(self, **kwargs):
                return {"updated_l0_summary": "", "updated_l1_handbook": "", "tips_list": [], "preferences_list": [], "changelog": ""}
        with self.assertRaises(ProviderError):
            get_strategy("three_tier").run_consolidation(provider=BadProvider(), dirty_records=[], current_l0_summary="old", current_l1_handbook="old")

    def test_consolidation_keeps_distinct_rules_with_same_first_line(self):
        from trimemory.rules import section_rule_blocks
        class Provider:
            def generate_structured(self, **kwargs):
                return {"updated_l0_summary": "## General Tips\n- same\n  second detail\n",
                        "updated_l1_handbook": "", "tips_list": [], "preferences_list": [], "changelog": ""}
        result = get_strategy("three_tier").run_consolidation(
            provider=Provider(), dirty_records=[], current_l0_summary="## General Tips\n- same\n  first detail\n",
            current_l1_handbook="")
        self.assertEqual(section_rule_blocks(result.updated_l0_summary, "General Tips"),
                         ["same\n  first detail", "same\n  second detail"])


if __name__ == "__main__":
    unittest.main()

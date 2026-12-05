from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trimemory.cli import main
from trimemory.mcp_server import TriMemoryMCPServer, serve_mcp_stdio
from trimemory.models import ConsolidationPatch, MemoryRecord
from trimemory.storage import StorageEngine

try:
    from tests._sandbox import IsolatedMemoryTestCase
except ImportError:
    from _sandbox import IsolatedMemoryTestCase


REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL_NAMES = {
    "memory_get_context", "memory_read_group", "memory_search",
    "memory_show", "memory_save_note",
}


class MCPTestCase(IsolatedMemoryTestCase):
    TEMP_PREFIX = "trimemory-mcp-"

    def setUp(self) -> None:
        super().setUp()
        self.engine = StorageEngine(self.home)
        self.errors = io.StringIO()
        self.server = self.make_server()

    def make_server(self, *, read_only=False):
        return TriMemoryMCPServer(
            memory_home=self.home, read_only=read_only, err_stream=self.errors,
        )

    def rpc(self, method, params=None, *, server=None):
        response = (server or self.server).handle_message({
            "jsonrpc": "2.0", "id": 1, "method": method,
            "params": {} if params is None else params,
        })
        self.assertIsNotNone(response)
        self.assertEqual(response["jsonrpc"], "2.0")
        self.assertEqual(response["id"], 1)
        return response

    def call_tool(self, name, arguments=None, *, server=None):
        response = self.rpc("tools/call", {
            "name": name, "arguments": {} if arguments is None else arguments,
        }, server=server)
        self.assertNotIn("error", response)
        return response["result"]

    def tool_payload(self, name, arguments=None, *, server=None):
        result = self.call_tool(name, arguments, server=server)
        self.assertIs(result["isError"], False, result)
        self.assertEqual(result["content"][0]["type"], "text")
        return json.loads(result["content"][0]["text"])

    def seed_scoped_records(self):
        for index, applicability in enumerate(("universal", "unknown", "agy_only", "codex_only")):
            self.engine.upsert_record(MemoryRecord(
                id=applicability, source_agent="codex", slug=applicability,
                category="note", title="MCP " + applicability,
                summary="## 检索记录\n\nmcpviewtoken 网络 " + applicability,
                applicability=applicability, updated_at=100 + index,
            ))

    def seed_context(self):
        self.engine.save_rules(tips=["shared-rule-marker"], preferences=[])
        self.engine.save_rules(tips=["agy-private-marker"], preferences=[], view="agy_only")
        self.engine.save_rules(tips=["codex-private-marker"], preferences=[], view="codex_only")

    def seed_groups(self):
        self.engine.apply_consolidation_patch(ConsolidationPatch(
            updated_l0_summary=self.engine.read_l0_summary(),
            updated_l1_handbook=(
                "# Task Group: 共享网络排障\n\n[applicability: universal]\n"
                "[workspace: /sandbox/network]\n\n排障正文 marker-diagnosis。\n\n"
                "# Task Group: 共享网络配置\n\n[applicability: universal]\n\n配置正文 marker-config。\n\n"
                "# Task Group: 旧版手册\n\n[applicability: unknown]\n\n旧版正文 marker-legacy。\n\n"
                "# Task Group: AGY 客户端约定\n\n[applicability: agy_only]\n\nAGY 专属正文。\n\n"
                "# Task Group: Codex 客户端约定\n\n[applicability: codex_only]\n\nCodex 专属正文。\n\n"
                "# Task Group: 归档手册\n\n[applicability: universal]\n\n已归档正文。\n"
            ),
        ))
        archived = next(record for record in self.engine.list_records(category="task_group")
                        if record.title == "归档手册")
        self.engine.archive_record(archived.id)

    def seed_show_record(self):
        return self.engine.upsert_record(MemoryRecord(
            id="show-record", source_agent="codex", slug="show-record",
            category="note", title="MCP 切片手册",
            summary=(
                "# MCP 手册\n介绍。\n概览正文。\n\n"
                "## 安装\n安装正文。\n\n## 检索\nneedle 定位正文。\n收尾。"
            ),
        ))

    def parse_wire(self, output):
        lines = output.splitlines()
        self.assertTrue(lines, "MCP stdout must contain JSON-RPC responses")
        messages = []
        for line in lines:
            self.assertTrue(line.strip(), "MCP stdout must not contain blank/log lines")
            message = json.loads(line)
            self.assertIsInstance(message, dict)
            self.assertEqual(message["jsonrpc"], "2.0")
            self.assertIn("id", message)
            self.assertNotEqual("result" in message, "error" in message)
            messages.append(message)
        return messages


class SharedViewTests(MCPTestCase):
    def test_engine_shared_filter_and_existing_views(self):
        self.seed_scoped_records()
        expected = {
            "shared": {"universal", "unknown"},
            "agy": {"universal", "unknown", "agy_only"},
            "codex": {"universal", "unknown", "codex_only"},
            "": {"universal", "unknown", "agy_only", "codex_only"},
        }
        for view, ids in expected.items():
            with self.subTest(view=view):
                self.assertEqual({record.id for record in self.engine.list_records(for_agent=view)}, ids)
                for query in ("mcpviewtoken", "网络", "网络 mcpviewtoken"):
                    with self.subTest(query=query):
                        self.assertEqual({record.id for record in self.engine.search(query, for_agent=view)}, ids)
        self.assertEqual({record.id for record in self.engine.list_records(for_agent="shared", limit=2)},
                         expected["shared"])
        self.assertEqual({record.id for record in self.engine.search("mcpviewtoken", for_agent="shared", limit=2)},
                         expected["shared"])
        self.assertEqual(self.engine.list_records(for_agent="shared", applicability="agy_only"), [])
        self.assertEqual(self.engine.search("mcpviewtoken", for_agent="shared", applicability="codex_only"), [])

    def test_cli_search_accepts_shared_and_filters_results(self):
        self.seed_scoped_records()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = main(["--home", str(self.home), "search", "mcpviewtoken", "--for-agent", "shared"])
        self.assertEqual(status, 0)
        self.assertEqual({record["id"] for record in json.loads(output.getvalue())["memories"]},
                         {"universal", "unknown"})


class MCPProtocolTests(MCPTestCase):
    def test_initialize_notification_and_ping(self):
        result = self.rpc("initialize", {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "sandbox-tests", "version": "1.0"},
        })["result"]
        self.assertEqual(result["protocolVersion"], "2024-11-05")
        self.assertIsInstance(result["capabilities"]["tools"], dict)
        self.assertEqual(result["serverInfo"]["name"], "trimemory")
        self.assertTrue(result["instructions"].strip())
        self.assertIsNone(self.server.handle_message({
            "jsonrpc": "2.0", "method": "notifications/initialized",
        }))
        self.assertEqual(self.rpc("ping")["result"], {})

    def test_tool_listing_and_read_only_write_rejection(self):
        self.assertEqual({tool["name"] for tool in self.rpc("tools/list")["result"]["tools"]}, TOOL_NAMES)
        read_only = self.make_server(read_only=True)
        self.assertEqual({tool["name"] for tool in self.rpc("tools/list", server=read_only)["result"]["tools"]},
                         TOOL_NAMES - {"memory_save_note"})
        result = self.call_tool("memory_save_note", {"title": "拒绝保存", "body": "只读模式"}, server=read_only)
        self.assertIs(result["isError"], True)
        self.assertEqual(self.engine.list_records(), [])

    def test_unknown_method_and_tool(self):
        self.assertEqual(self.rpc("unknown/method")["error"]["code"], -32601)
        self.assertIs(self.call_tool("unknown_tool")["isError"], True)


class MCPToolTests(MCPTestCase):
    def test_get_context_defaults_to_shared_and_accepts_explicit_agy_view(self):
        self.seed_context()
        shared = self.tool_payload("memory_get_context")
        self.assertEqual(shared["view"], "shared")
        self.assertIn("shared-rule-marker", shared["content"])
        self.assertNotIn("agy-private-marker", shared["content"])
        self.assertNotIn("codex-private-marker", shared["content"])
        agy = self.tool_payload("memory_get_context", {"view": "agy"})
        self.assertEqual(agy["view"], "agy")
        self.assertIn("shared-rule-marker", agy["content"])
        self.assertIn("agy-private-marker", agy["content"])
        self.assertNotIn("codex-private-marker", agy["content"])

    def test_read_group_lists_active_shared_groups_and_opt_in_private_groups(self):
        self.seed_groups()
        shared = self.tool_payload("memory_read_group")
        self.assertEqual(shared["mode"], "list")
        shared_titles = {group["title"] for group in shared["groups"]}
        self.assertEqual(shared_titles, {"共享网络排障", "共享网络配置", "旧版手册"})
        all_groups = self.tool_payload("memory_read_group", {"include_client_specific": True})
        self.assertEqual({group["title"] for group in all_groups["groups"]},
                         shared_titles | {"AGY 客户端约定", "Codex 客户端约定"})

    def test_read_group_exact_and_unique_substring_return_chapter_body(self):
        self.seed_groups()
        for title in ("共享网络排障", "排障"):
            with self.subTest(title=title):
                group = self.tool_payload("memory_read_group", {"group_title": title})
                self.assertEqual(group["title"], "共享网络排障")
                self.assertIn("marker-diagnosis", group["content"])
                self.assertNotIn("marker-config", group["content"])

    def test_read_group_ambiguous_missing_and_hidden_titles(self):
        self.seed_groups()
        ambiguous = self.tool_payload("memory_read_group", {"group_title": "共享网络"})
        self.assertEqual(ambiguous["mode"], "ambiguous")
        self.assertEqual(set(ambiguous["candidates"]), {"共享网络排障", "共享网络配置"})
        for title in ("不存在的章节", "AGY 客户端约定", "Codex 客户端约定", "归档手册"):
            with self.subTest(title=title):
                self.assertIs(self.call_tool("memory_read_group", {"group_title": title})["isError"], True)

    def test_search_returns_compact_shared_cards_and_allows_client_specific_opt_in(self):
        self.seed_scoped_records()
        shared = self.tool_payload("memory_search", {"query": "mcpviewtoken"})
        self.assertEqual({record["id"] for record in shared["memories"]}, {"universal", "unknown"})
        for card in shared["memories"]:
            self.assertNotIn("summary", card)
            self.assertNotIn("raw_memory", card)
            self.assertGreater(card["body_chars"], 0)
            self.assertEqual(card["body_lines"], 3)
            self.assertEqual(card["match_line"], 3)
            self.assertEqual(card["match_heading"], "## 检索记录")
        all_records = self.tool_payload("memory_search", {
            "query": "mcpviewtoken", "include_client_specific": True,
        })
        self.assertEqual({record["id"] for record in all_records["memories"]},
                         {"universal", "unknown", "agy_only", "codex_only"})
        self.assertTrue(all(record.recall_count == 0 for record in self.engine.list_records()))

    def test_show_supports_outline_section_lines_and_around(self):
        record = self.seed_show_record()
        outline = self.tool_payload("memory_show", {"id_or_slug": record.id, "outline": True})
        self.assertEqual([heading["title"] for heading in outline["headings"]], ["MCP 手册", "安装", "检索"])
        self.assertNotIn("summary", outline["record"])
        section = self.tool_payload("memory_show", {"id_or_slug": record.slug, "section": "安装"})
        self.assertEqual(section["record"]["content"], "## 安装\n安装正文。\n")
        self.assertEqual(section["record"]["line_range"], [5, 7])
        lines = self.tool_payload("memory_show", {"id_or_slug": record.id, "lines": "1:3"})
        self.assertEqual(lines["record"]["content"], "# MCP 手册\n介绍。\n概览正文。")
        self.assertEqual(lines["record"]["line_range"], [1, 3])
        around = self.tool_payload("memory_show", {
            "id_or_slug": record.id, "around": "needle", "context_lines": 0,
        })
        self.assertEqual(around["record"]["content"], "needle 定位正文。")
        self.assertEqual(around["record"]["matches"][0]["start_line"], 9)
        self.assertEqual(around["record"]["matches"][0]["end_line"], 9)

    def test_show_bumps_recall_count_in_normal_mode(self):
        record = self.seed_show_record()
        self.assertEqual(self.engine.get_record(record.id).recall_count, 0)
        payload = self.tool_payload("memory_show", {"id_or_slug": record.id})
        self.assertIs(payload["recall_bumped"], True)
        self.assertEqual(payload["record"]["summary"], record.summary)
        self.assertEqual(payload["record"]["recall_count"], 1)
        self.assertEqual(self.engine.get_record(record.id).recall_count, 1)

    def test_show_read_only_does_not_bump_recall_count(self):
        record = self.seed_show_record()
        read_only = self.make_server(read_only=True)
        payload = self.tool_payload("memory_show", {"id_or_slug": record.id}, server=read_only)
        self.assertIs(payload["recall_bumped"], False)
        self.assertEqual(payload["recall_count"], 0)
        self.assertEqual(payload["record"]["summary"], record.summary)
        self.assertEqual(self.engine.get_record(record.id).recall_count, 0)

    def test_show_returns_body_when_recall_write_fails(self):
        record = self.seed_show_record()
        original_get_record = StorageEngine.get_record

        def fail_recall_write(engine, id_or_slug, *, bump_recall=False):
            if bump_recall:
                raise sqlite3.OperationalError("simulated recall writer lock")
            return original_get_record(engine, id_or_slug, bump_recall=False)

        with patch.object(StorageEngine, "get_record", autospec=True, side_effect=fail_recall_write) as mocked:
            result = self.call_tool("memory_show", {"id_or_slug": record.id})
        self.assertTrue(any(call.kwargs.get("bump_recall") for call in mocked.call_args_list))
        self.assertIs(result["isError"], False)
        payload = json.loads(result["content"][0]["text"])
        self.assertIs(payload["recall_bumped"], False)
        self.assertEqual(payload["recall_count"], 0)
        self.assertEqual(payload["record"]["summary"], record.summary)
        self.assertEqual(self.engine.get_record(record.id).recall_count, 0)

    def test_save_note_persists_and_is_immediately_searchable(self):
        saved = self.tool_payload("memory_save_note", {
            "title": "Gemini App MCP 笔记", "body": "instantmcptoken 实测保存结论。",
            "tags": ["mcp", "sandbox"],
        })
        self.assertEqual(saved["status"], "saved")
        self.assertIs(saved["consolidated"], False)
        self.assertEqual(saved["record"]["source_agent"], "gemini_app")
        record = StorageEngine(self.home, read_only=True).get_record(saved["record"]["id"])
        self.assertIsNotNone(record)
        self.assertEqual(record.source_agent, "gemini_app")
        self.assertEqual(record.category, "note")
        self.assertIsNone(record.consolidated_at)
        self.assertTrue((self.home / "storage/memory.sqlite").is_file())
        self.assertTrue(record.source_file)
        path = self.home / record.source_file
        self._assert_inside_sandbox(path, "MCP note source_file")
        self.assertTrue(path.is_file())
        self.assertIn("instantmcptoken", path.read_text(encoding="utf-8"))
        found = self.tool_payload("memory_search", {"query": "instantmcptoken"})
        self.assertEqual([item["id"] for item in found["memories"]], [record.id])

    def test_save_note_rejects_task_group_category_without_writing(self):
        result = self.call_tool("memory_save_note", {
            "title": "非法章节", "body": "不能直接创建 Task Group。", "category": "task_group",
        })
        self.assertIs(result["isError"], True)
        self.assertEqual(self.engine.list_records(), [])
        self.assertEqual(list((self.home / "notes").glob("*.md")), [])


class MCPStdioTests(MCPTestCase):
    def client_messages(self):
        return [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "sandbox-cli-tests", "version": "1.0"},
            }},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "memory_get_context", "arguments": {},
            }},
        ]

    def assert_client_responses(self, output):
        messages = self.parse_wire(output)
        self.assertEqual([message["id"] for message in messages], [1, 2, 3])
        self.assertEqual(messages[0]["result"]["serverInfo"]["name"], "trimemory")
        self.assertEqual({tool["name"] for tool in messages[1]["result"]["tools"]}, TOOL_NAMES)
        self.assertIs(messages[2]["result"]["isError"], False)
        context = json.loads(messages[2]["result"]["content"][0]["text"])
        self.assertEqual(context["view"], "shared")
        self.assertIn("shared-rule-marker", context["content"])
        self.assertNotIn("agy-private-marker", context["content"])
        self.assertNotIn("codex-private-marker", context["content"])

    def test_serve_stdio_handles_blank_invalid_and_multiple_json_lines(self):
        incoming = io.StringIO(
            "\n" + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
            + "  \n{invalid-json\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}) + "\n"
        )
        outgoing = io.StringIO()
        status = serve_mcp_stdio(
            memory_home=self.home, in_stream=incoming, out_stream=outgoing, err_stream=self.errors,
        )
        self.assertEqual(status, 0)
        messages = self.parse_wire(outgoing.getvalue())
        self.assertEqual([message["id"] for message in messages], [1, None, 2, 3])
        self.assertEqual(messages[1]["error"]["code"], -32700)
        self.assertEqual(messages[2]["result"], {})
        self.assertEqual({tool["name"] for tool in messages[3]["result"]["tools"]}, TOOL_NAMES)

    def test_cli_main_mcp_keeps_stdout_clean(self):
        self.seed_context()
        wire = "".join(json.dumps(message) + "\n" for message in self.client_messages())
        outgoing = io.StringIO()
        with patch("sys.stdin", io.StringIO(wire)), contextlib.redirect_stdout(outgoing), \
                contextlib.redirect_stderr(self.errors):
            status = main(["--home", str(self.home), "mcp"])
        self.assertEqual(status, 0)
        self.assert_client_responses(outgoing.getvalue())

    def test_cli_subprocess_mcp_uses_isolated_home_and_clean_jsonrpc_stdout(self):
        self.seed_context()
        env = os.environ.copy()
        env.update({
            "PYTHONPATH": str(REPO_ROOT / "src"),
            "TRIMEMORY_HOME": str(self.home),
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        result = subprocess.run(
            [sys.executable, "-m", "trimemory.cli", "--home", str(self.home), "mcp"],
            cwd=str(REPO_ROOT), env=env, text=True, capture_output=True, timeout=20,
            input="".join(json.dumps(message) + "\n" for message in self.client_messages()),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_client_responses(result.stdout)

    def test_null_params_and_null_arguments_compatible(self):
        self.seed_context()
        server = self.make_server()
        listed = server.handle_message({"jsonrpc": "2.0", "id": 10, "method": "tools/list", "params": None})
        self.assertEqual({tool["name"] for tool in listed["result"]["tools"]}, TOOL_NAMES)
        called = server.handle_message({
            "jsonrpc": "2.0", "id": 11, "method": "tools/call",
            "params": {"name": "memory_get_context", "arguments": None},
        })
        self.assertIs(called["result"]["isError"], False)
        ctx = json.loads(called["result"]["content"][0]["text"])
        self.assertEqual(ctx["view"], "shared")
        self.assertIn("shared-rule-marker", ctx["content"])

    def test_sandbox_permission_denied_surfaces_clear_error_without_sync_mkdir_fallback(self):
        self.seed_context()
        with patch("trimemory.storage.engine.os.stat", side_effect=PermissionError(1, "Operation not permitted")):
            with self.assertRaises(PermissionError):
                StorageEngine(self.home, read_only=True)
            result = self.call_tool("memory_get_context", {})
        self.assertIs(result["isError"], True)
        err_text = json.loads(result["content"][0]["text"])["error"]
        self.assertIn("sandbox", err_text.lower())
        self.assertIn(str(self.home), err_text)
        self.assertNotIn("File exists", err_text)

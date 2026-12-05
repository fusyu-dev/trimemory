from __future__ import annotations

"""Standard-library MCP server with line-delimited and Content-Length stdio."""

import json
import math
from pathlib import Path
import sqlite3
import sys
from typing import Any

from .config import resolve_memory_home
from .hierarchy import parse_l1_groups
from .models import VALID_APPLICABILITIES, VALID_CATEGORIES, VERSION
from .storage.engine import StorageEngine, _parse_markdown
from .storage.state import StateManager


_VIEWS = ("shared", "agy", "codex")
_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
_NOTE_CATEGORIES = tuple(
    category for category in ("note", "tip", "preference", "troubleshooting", "runbook")
    if category in VALID_CATEGORIES
)


def _tool(name: str, description: str, properties: dict[str, Any],
          required: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object", "properties": properties,
            "required": list(required), "additionalProperties": False,
        },
    }


def _tool_definitions() -> list[dict[str, Any]]:
    return [
        _tool("memory_get_context", "Read L0 preferences, environment rules, and L1/L2 routing first.", {
            "view": {"type": "string", "enum": list(_VIEWS)},
        }),
        _tool("memory_read_group", "List active L1 task groups or read a group and its L2 references.", {
            "group_title": {"type": "string"},
            "include_client_specific": {"type": "boolean", "default": False},
        }),
        _tool("memory_search", "Search L2 memories and return compact cards for memory_show.", {
            "query": {"type": "string"},
            "workspace": {"type": "string"},
            "category": {"type": "string"},
            "limit": {"type": "integer", "default": 8},
            "include_client_specific": {"type": "boolean", "default": False},
            "include_inactive": {"type": "boolean", "default": False},
        }, ("query",)),
        _tool("memory_show", "Read an L2 memory, optionally by outline, section, lines, or matching text.", {
            "id_or_slug": {"type": "string"},
            "outline": {"type": "boolean"},
            "section": {"type": "string"},
            "lines": {"type": "string"},
            "around": {"type": "string"},
            "context_lines": {"type": "integer", "default": 5},
            "raw": {"type": "boolean"},
        }, ("id_or_slug",)),
        _tool("memory_save_note", "Save an explicitly requested fact, preference, note, or key conclusion; consolidation is deferred.", {
            "title": {"type": "string"},
            "body": {"type": "string"},
            "category": {"type": "string", "default": "note", "enum": list(_NOTE_CATEGORIES)},
            "workspace": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "applicability": {"type": "string", "default": "universal", "enum": list(VALID_APPLICABILITIES)},
        }, ("title", "body")),
    ]


def _validate_arguments(arguments: Any, schema: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise ValueError("tool arguments must be an object")
    properties = schema["properties"]
    for name in schema["required"]:
        if name not in arguments:
            raise ValueError("missing required argument: " + name)
    for name, value in arguments.items():
        if name not in properties:
            raise ValueError("unknown argument: " + str(name))
        spec = properties[name]
        kind = spec["type"]
        valid = (
            (kind == "string" and isinstance(value, str))
            or (kind == "boolean" and isinstance(value, bool))
            or (kind == "integer" and isinstance(value, int) and not isinstance(value, bool))
            or (kind == "array" and isinstance(value, list)
                and all(isinstance(item, str) for item in value))
        )
        if not valid:
            raise ValueError(name + " must be of type " + kind)
        if "enum" in spec and value not in spec["enum"]:
            raise ValueError("invalid " + name + "; expected one of: " + ", ".join(spec["enum"]))
    return arguments


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _diagnose(stream: Any, message: str) -> None:
    try:
        stream.write("TriMemory MCP: " + message + "\n")
        stream.flush()
    except (OSError, ValueError, TypeError):
        pass


class TriMemoryMCPServer:
    def __init__(
        self,
        *,
        memory_home: str | Path | None = None,
        read_only: bool = False,
        source_agent: str = "gemini_app",
        default_view: str = "shared",
        err_stream: Any = None,
    ) -> None:
        if default_view not in _VIEWS:
            raise ValueError("invalid default_view; expected shared, agy, or codex")
        self.memory_home = resolve_memory_home(memory_home)
        self.read_only = read_only
        self.source_agent = (source_agent or "").strip() or "gemini_app"
        self.default_view = default_view
        self.err_stream = sys.stderr if err_stream is None else err_stream

    def list_tools(self) -> list[dict[str, Any]]:
        return [tool for tool in _tool_definitions()
                if not self.read_only or tool["name"] != "memory_save_note"]

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(message, dict):
            return _rpc_error(None, -32600, "Invalid Request: expected an object")
        request_id = message.get("id")
        valid_id = (
            request_id is None or isinstance(request_id, str)
            or (isinstance(request_id, (int, float)) and not isinstance(request_id, bool)
                and (not isinstance(request_id, float) or math.isfinite(request_id)))
        )
        method = message.get("method")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str) or not valid_id:
            return _rpc_error(None, -32600, "Invalid Request")
        if "id" not in message or method in ("notifications/initialized", "notifications/cancelled"):
            return None
        if method not in ("initialize", "ping", "tools/list", "tools/call"):
            return _rpc_error(request_id, -32601, "Method not found: " + method)
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if method == "tools/call":
                return self._tool_response(request_id, error="tools/call params must be an object")
            return _rpc_error(request_id, -32602, "Invalid params: expected an object")
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if isinstance(requested, str) and requested in _PROTOCOL_VERSIONS else _PROTOCOL_VERSIONS[0]
            instructions = (
                "Memory has three tiers: L0 routing → L1 task-group handbooks → L2 detailed records. "
                "For tasks involving user preferences, local environments/services, historical project "
                "context, troubleshooting experience, or operational conventions, call memory_get_context "
                "first, then memory_read_group or memory_search followed by memory_show as needed. "
                "Call memory_save_note only when the user explicitly asks to remember a fact, preference, "
                "or note, or to preserve a key conclusion."
            )
            if self.read_only:
                instructions += " Read-only mode is enabled; writes are disabled."
            result = {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "trimemory", "version": VERSION},
                "instructions": instructions,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": self.list_tools()}
        else:
            try:
                name = params.get("name")
                if not isinstance(name, str) or not name:
                    raise ValueError("tool name must be a non-empty string")
                if name == "memory_save_note" and self.read_only:
                    raise ValueError("memory_save_note is disabled in read-only mode")
                definition = next((tool for tool in self.list_tools() if tool["name"] == name), None)
                if definition is None:
                    raise ValueError("unknown tool: " + name)
                raw_arguments = params.get("arguments")
                arguments = _validate_arguments({} if raw_arguments is None else raw_arguments, definition["inputSchema"])
                payload = getattr(self, "_" + name)(arguments)
                return self._tool_response(request_id, payload=payload)
            except PermissionError as exc:
                msg = (
                    f"Permission denied accessing memory directory '{self.memory_home}' ({exc}). "
                    f"This is typically blocked by the client MCP sandbox; enable file read/write "
                    f"access for '{self.memory_home}' in the MCP server sandbox settings."
                )
                _diagnose(self.err_stream, "tool call failed: " + msg)
                return self._tool_response(request_id, error=msg)
            except Exception as exc:
                _diagnose(self.err_stream, "tool call failed: " + str(exc))
                return self._tool_response(request_id, error=str(exc))
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _tool_response(request_id: Any, *, payload: Any = None,
                       error: str | None = None) -> dict[str, Any]:
        text = (json.dumps({"error": error}, ensure_ascii=False) if error is not None
                else json.dumps(payload, ensure_ascii=False, indent=2))
        return {
            "jsonrpc": "2.0", "id": request_id,
            "result": {"content": [{"type": "text", "text": text}], "isError": error is not None},
        }

    def _memory_get_context(self, args: dict[str, Any]) -> dict[str, Any]:
        view = args.get("view", self.default_view)
        text = StorageEngine(self.memory_home, read_only=True).read_l0_summary(view)
        return {"view": view, "chars": len(text), "empty": not bool(text.strip()), "content": text}

    def _memory_read_group(self, args: dict[str, Any]) -> dict[str, Any]:
        handbook = StorageEngine(self.memory_home, read_only=True).read_l1_handbook()
        metadata, _ = _parse_markdown(handbook)
        statuses = metadata.get("trimemory_task_groups") or metadata.get("agent_memory_task_groups", {})
        if not isinstance(statuses, dict):
            raise ValueError("invalid task group status metadata")
        excluded = set()
        if not args.get("include_client_specific", False):
            if self.default_view == "shared":
                excluded.update(("agy_only", "codex_only"))
            elif self.default_view == "agy":
                excluded.add("codex_only")
            elif self.default_view == "codex":
                excluded.add("agy_only")
        groups = [group for group in parse_l1_groups(handbook, statuses)
                  if group.is_active and group.applicability not in excluded]
        title = args.get("group_title", "").strip()
        if not title:
            items = [{
                "title": group.title, "workspace": group.workspace,
                "applicability": group.applicability or "universal",
                "ref_count": len(group.ref_items), "chars": len(handbook[group.start:group.end]),
            } for group in groups]
            return {"mode": "list", "count": len(items), "groups": items}
        matches = [group for group in groups if group.title.strip().casefold() == title.casefold()]
        if not matches:
            matches = [group for group in groups if title.casefold() in group.title.casefold()]
        if not matches:
            raise ValueError("task group not found: " + title + "; available titles: "
                             + (", ".join(group.title for group in groups) or "(none)"))
        if len(matches) > 1:
            return {"mode": "ambiguous", "query": title, "candidates": [group.title for group in matches]}
        group = matches[0]
        return {
            "mode": "group", "title": group.title, "workspace": group.workspace,
            "applicability": group.applicability or "universal", "ref_count": len(group.ref_items),
            "narrative": group.narrative_body, "refs": group.ref_body,
            "content": handbook[group.start:group.end].strip(),
        }

    def _memory_search(self, args: dict[str, Any]) -> dict[str, Any]:
        from .cli import _search_hit_card

        query = args["query"]
        if not query.strip():
            raise ValueError("query must not be empty")
        category = args.get("category", "")
        if category and category not in VALID_CATEGORIES:
            raise ValueError("invalid category")
        limit = max(1, min(25, args.get("limit", 8)))
        effective_for_agent = "" if args.get("include_client_specific", False) else self.default_view
        engine = StorageEngine(self.memory_home, read_only=True)
        options = {
            "workspace": args.get("workspace", ""), "category": category,
            "include_inactive": args.get("include_inactive", False),
        }
        try:
            records = engine.search(query, for_agent=effective_for_agent, limit=limit, **options)
        except ValueError:
            if effective_for_agent != "shared":
                raise
            # Older engines lack a shared view. Fetch enough ranked hits before filtering.
            fetch_limit = limit
            while True:
                hits = engine.search(query, for_agent="", limit=fetch_limit, **options)
                records = [record for record in hits if record.applicability not in ("agy_only", "codex_only")]
                if len(records) >= limit or len(hits) < fetch_limit:
                    records = records[:limit]
                    break
                fetch_limit *= 2
        cards = [_search_hit_card(record, query) for record in records]
        return {"query": query, "for_agent": effective_for_agent, "count": len(cards), "memories": cards}

    def _memory_show(self, args: dict[str, Any]) -> dict[str, Any]:
        from .cli import _format_record_view_bridge

        token = args["id_or_slug"].strip()
        if not token:
            raise ValueError("id_or_slug must not be empty")
        engine = StorageEngine(self.memory_home, read_only=True)
        record = engine.get_record(token, bump_recall=False)
        if record is None:
            raise ValueError("memory not found: " + token)
        result = _format_record_view_bridge(
            engine, record, raw=args.get("raw", False), outline=args.get("outline", False),
            section=args.get("section"), lines=args.get("lines"), around=args.get("around"),
            context_lines=args.get("context_lines", 5),
        )
        result["recall_bumped"] = False
        result["recall_count"] = record.recall_count
        if not self.read_only:
            try:
                bumped = StorageEngine(self.memory_home, read_only=False).get_record(record.id, bump_recall=True)
                if bumped is not None:
                    result["recall_bumped"] = True
                    result["recall_count"] = bumped.recall_count
                    if isinstance(result.get("record"), dict):
                        result["record"]["recall_count"] = bumped.recall_count
                        result["record"]["last_recalled_at"] = bumped.last_recalled_at
            except (sqlite3.OperationalError, OSError, TimeoutError) as exc:
                _diagnose(self.err_stream, "recall update skipped: " + str(exc))
        return result

    def _memory_save_note(self, args: dict[str, Any]) -> dict[str, Any]:
        from .storage.record_edit import edit_record

        if self.read_only:
            raise ValueError("memory_save_note is disabled in read-only mode")
        if not args["title"].strip() or not args["body"].strip():
            raise ValueError("title and body must not be empty")
        data = dict(args)
        data.setdefault("category", "note")
        data.setdefault("applicability", "universal")
        if data["category"] not in _NOTE_CATEGORIES:
            raise ValueError("invalid category")
        if data["applicability"] not in VALID_APPLICABILITIES:
            raise ValueError("invalid applicability")
        record = edit_record(data)
        record.source_agent = self.source_agent or "gemini_app"
        try:
            with StateManager(memory_home=self.memory_home).lock("consolidate", timeout=5.0):
                saved = StorageEngine(self.memory_home, read_only=False).upsert_record(record, mark_consolidated=False)
        except TimeoutError as exc:
            raise TimeoutError("memory_save_note is busy acquiring a memory lock; retry shortly: " + str(exc)) from exc
        return {"status": "saved", "consolidated": False, "record": saved.to_dict()}


class _StdioTransport:
    """Keep byte lengths correct on real pipes and injectable text/binary streams."""

    def __init__(self, in_stream: Any, out_stream: Any) -> None:
        self.input = getattr(in_stream, "buffer", in_stream)
        self.output = getattr(out_stream, "buffer", out_stream)
        self.framed = False

    def read(self) -> str | bytes | None:
        while True:
            line = self.input.readline()
            if not line:
                return None
            if line.strip():
                break
        header = line.decode("ascii", errors="replace") if isinstance(line, bytes) else line
        self.framed = header.lower().startswith("content-length:")
        if not self.framed:
            return line
        length = None
        while True:
            name, separator, value = header.strip().partition(":")
            if not separator:
                raise ValueError("invalid Content-Length frame header")
            if name.lower() == "content-length":
                if length is not None or not value.strip().isascii() or not value.strip().isdecimal():
                    raise ValueError("invalid Content-Length")
                length = int(value.strip())
            line = self.input.readline()
            if not line:
                raise EOFError("incomplete Content-Length frame headers")
            if not line.strip():
                break
            header = line.decode("ascii", errors="replace") if isinstance(line, bytes) else line
        if length is None:
            raise ValueError("missing Content-Length")
        chunks = []
        remaining = length
        # Text-only test streams count characters; UTF-8 Content-Length still counts bytes.
        binary = isinstance(line, bytes)
        while remaining:
            chunk = self.input.read(remaining if binary else 1)
            if not chunk:
                raise EOFError("incomplete Content-Length frame body")
            remaining -= len(chunk) if binary else len(chunk.encode("utf-8"))
            if remaining < 0:
                raise ValueError("Content-Length splits a UTF-8 character")
            chunks.append(chunk)
        return b"".join(chunks) if binary else "".join(chunks)

    def write(self, response: dict[str, Any]) -> None:
        body = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
        wire = ("Content-Length: " + str(len(body.encode("utf-8"))) + "\r\n\r\n" + body
                if self.framed else body + "\n")
        try:
            self.output.write(wire)
        except TypeError:
            self.output.write(wire.encode("utf-8"))
        self.output.flush()


def _reject_json_constant(value: str) -> Any:
    raise ValueError("invalid JSON constant: " + value)


def serve_mcp_stdio(
    *,
    memory_home: str | Path | None = None,
    read_only: bool = False,
    source_agent: str = "gemini_app",
    default_view: str = "shared",
    in_stream: Any = None,
    out_stream: Any = None,
    err_stream: Any = None,
) -> int:
    errors = sys.stderr if err_stream is None else err_stream
    server = TriMemoryMCPServer(
        memory_home=memory_home, read_only=read_only, source_agent=source_agent,
        default_view=default_view, err_stream=errors,
    )
    transport = _StdioTransport(
        sys.stdin if in_stream is None else in_stream,
        sys.stdout if out_stream is None else out_stream,
    )
    try:
        while True:
            try:
                raw = transport.read()
            except (ValueError, EOFError, UnicodeError) as exc:
                _diagnose(errors, str(exc))
                transport.write(_rpc_error(None, -32700, "Parse error: " + str(exc)))
                # Framing errors lose the message boundary, so do not consume body bytes as requests.
                return 1
            if raw is None:
                return 0
            try:
                message = json.loads(raw, parse_constant=_reject_json_constant)
            except (ValueError, UnicodeError) as exc:
                _diagnose(errors, "invalid JSON: " + str(exc))
                response = _rpc_error(None, -32700, "Parse error")
            else:
                response = server.handle_message(message)
            if response is not None:
                transport.write(response)
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    except OSError as exc:
        _diagnose(errors, "stdio failed: " + str(exc))
        return 1

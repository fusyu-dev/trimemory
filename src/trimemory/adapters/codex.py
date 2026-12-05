from __future__ import annotations

import copy
import json
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

from trimemory.models import CanonicalSession, CanonicalTurn
from .base import (
    SessionAdapter,
    _shorten,
    extract_shell_recalled_l2_files,
    has_nomem_in_text,
    is_after_unignore,
    iter_jsonl,
    memory_root_prefixes,
    parse_timestamp,
    register_adapter,
    resolve_git_worktree_root,
)


_BOILERPLATE = re.compile(
    r"\A\s*(?:<(environment_context|permissions instructions|external_codex_apps_[a-z0-9_]+)>[\s\S]*?</\1>"
    r"|(?:#\s*AGENTS\.md instructions[^\n]*\n[\s\S]*?)?<INSTRUCTIONS>[\s\S]*?</INSTRUCTIONS>)\s*\Z",
    re.IGNORECASE,
)
_METADATA_CACHE_MAX = 16384
_METADATA_CACHE: OrderedDict[tuple[str, int, int], dict[str, Any]] = OrderedDict()
_METADATA_CACHE_LOCK = threading.Lock()


def _metadata(path: Path) -> dict[str, Any]:
    path = Path(path)
    st = path.stat()
    cache_key = (str(path), st.st_mtime_ns, st.st_size)
    with _METADATA_CACHE_LOCK:
        cached = _METADATA_CACHE.get(cache_key)
        if cached is not None:
            _METADATA_CACHE.move_to_end(cache_key)
            return copy.deepcopy(cached)
    with path.open(encoding="utf-8") as handle:
        try:
            first = json.loads(handle.readline())
        except ValueError as exc:
            raise ValueError("Invalid Codex session metadata: " + str(path)) from exc
    if not isinstance(first, dict) or first.get("type") != "session_meta" or not isinstance(first.get("payload"), dict) or not first["payload"].get("id"):
        raise ValueError("Missing Codex session metadata: " + str(path))
    payload = first["payload"]
    with _METADATA_CACHE_LOCK:
        _METADATA_CACHE[cache_key] = copy.deepcopy(payload)
        _METADATA_CACHE.move_to_end(cache_key)
        while len(_METADATA_CACHE) > _METADATA_CACHE_MAX:
            _METADATA_CACHE.popitem(last=False)
    return copy.deepcopy(payload)


def _has_git(path: Path, *, stop_root: Path | None = None) -> bool:
    cur = path
    while True:
        try:
            if (cur / ".git").exists():
                return True
        except OSError:
            return False
        if stop_root is not None and cur == stop_root:
            return False
        if cur.parent == cur:
            return False
        cur = cur.parent


def _normalize_codex_workspace(raw_cwd: str, *, _depth: int = 0) -> str:
    cwd = (raw_cwd or "").strip()
    if not cwd or _depth >= 3:
        return ""
    path = Path(cwd).expanduser()
    parts = path.parts
    for i in range(len(parts) - 1):
        is_codex_wt = parts[i:i + 2] == (".codex", "worktrees")
        is_agy_wt = i + 2 < len(parts) and parts[i:i + 3] == (".gemini", "antigravity", "worktrees")
        if is_codex_wt or is_agy_wt:
            main_repo = resolve_git_worktree_root(path)
            if main_repo and main_repo != str(path):
                return _normalize_codex_workspace(main_repo, _depth=_depth + 1)
            return ""
    # Codex Desktop on macOS creates ~/Documents/Codex as its default scratch directory.
    for i in range(len(parts) - 1):
        if parts[i:i + 2] == ("Documents", "Codex"):
            stop_root = Path(*parts[:i + 2])
            return str(path) if _has_git(path, stop_root=stop_root) else ""
    return cwd


def _finalize_codex_turn(messages: list[tuple[str, str]]) -> str:
    if not messages:
        return ""
    preferred_idx = -1
    for idx, (_, phase) in enumerate(messages):
        if phase == "final_answer":
            preferred_idx = idx
    chosen_idx = preferred_idx if preferred_idx >= 0 else len(messages) - 1
    final_text = messages[chosen_idx][0]
    if len(final_text) >= 200:
        return final_text
    excerpts: list[str] = []
    seen: set[str] = set()
    for idx, (text, _) in enumerate(messages):
        if idx != chosen_idx and len(text) >= 300 and text != final_text and text not in seen:
            seen.add(text)
            excerpts.append(text)
    if not excerpts:
        return final_text
    bounded = _shorten("\n\n".join(excerpts), 2000)
    return bounded + "\n\n" + final_text


def _message_text(content: object, item_type: str) -> str:
    if not isinstance(content, list):
        return ""
    chunks = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == item_type and isinstance(item.get("text"), str):
            text = item["text"].strip()
            if text and not (item_type == "input_text" and _BOILERPLATE.fullmatch(text)):
                chunks.append(text)
    return "\n\n".join(chunks)


@register_adapter
class CodexAdapter(SessionAdapter):
    name = "codex"

    def _candidate_files(self) -> list[Path]:
        home = self.config.ingest.resolve_codex_home_dir()
        return list((home / "sessions").rglob("*.jsonl")) + list((home / "archived_sessions").glob("*.jsonl"))

    def discover_files(self) -> list[tuple[str, Path, float]]:
        result: dict[str, tuple[str, Path, float]] = {}
        for path in sorted(self._candidate_files()):
            try:
                meta = _metadata(path)
                key = "codex:" + str(meta["id"])
                entry = (key, path, path.stat().st_mtime)
                if key not in result or entry[2] > result[key][2]:
                    result[key] = entry
            except (OSError, ValueError, UnicodeError):
                continue
        return sorted(result.values(), key=lambda entry: entry[0])

    def find_session_file(self, session_key: str) -> Path | None:
        if session_key.startswith("codex:"):
            raw_id = session_key[6:].strip()
        elif ":" in session_key:
            return None
        else:
            raw_id = session_key.strip()
        if not raw_id:
            return None
        candidates = sorted(self._candidate_files())
        name_matches = [path for path in candidates if raw_id in path.name]
        others = [path for path in candidates if raw_id not in path.name]
        for group in (name_matches, others):
            best_path: Path | None = None
            best_mtime = -1.0
            for path in group:
                try:
                    meta = _metadata(path)
                    if str(meta.get("id") or "") == raw_id:
                        mtime = path.stat().st_mtime
                        if best_path is None or mtime > best_mtime:
                            best_path = path
                            best_mtime = mtime
                except (OSError, ValueError, UnicodeError):
                    continue
            if best_path is not None:
                return best_path
        return None

    def parse_session(self, path: Path, *, unignored_at: float = 0.0) -> CanonicalSession:
        path = Path(path)
        meta = _metadata(path)
        raw_id = str(meta["id"])
        raw_cwd = str(meta.get("cwd") or "")
        workspace = _normalize_codex_workspace(raw_cwd)
        session = CanonicalSession("codex:" + raw_id, self.name, raw_id, workspace, str(path), path.stat().st_mtime)
        source = meta.get("source")
        structural_skip: str | None = None
        if isinstance(source, dict) and "subagent" in source:
            structural_skip = "codex_subagent"
        elif meta.get("thread_source") == "automation":
            structural_skip = "codex_automation"
        is_exec = source == "exec" or meta.get("originator") == "codex_exec"
        if structural_skip is None and is_exec and self.config.ingest.exclude_all_codex_exec:
            structural_skip = "codex_headless_exec"
        roots = memory_root_prefixes(getattr(self, "memory_home", None))
        recalled_seen: set[str] = set()
        current = None
        last_user_ts = 0.0
        has_internal_guard = False
        first_user = True
        assistant_messages: list[tuple[str, str]] = []
        default_cwd = workspace or raw_cwd
        for obj in iter_jsonl(path):
            payload = obj.get("payload")
            if obj.get("type") != "response_item" or not isinstance(payload, dict):
                continue
            ptype = payload.get("type")
            if ptype in ("custom_tool_call", "function_call", "local_shell_call"):
                if payload.get("name") != "apply_patch":
                    obj_ts = parse_timestamp(obj.get("timestamp"))
                    eff_ts = (current.timestamp if (current is not None and current.timestamp) else last_user_ts) or obj_ts
                    if structural_skip is not None:
                        allow_recall = bool(eff_ts) and ((not unignored_at) or eff_ts > unignored_at)
                    else:
                        allow_recall = current is not None and (
                            (not unignored_at) or (bool(current.timestamp) and current.timestamp > unignored_at)
                        )
                    if allow_recall:
                        raw_cmd = payload.get("input") or payload.get("arguments") or payload.get("action")
                        if isinstance(raw_cmd, dict):
                            cmd_text = json.dumps(raw_cmd, ensure_ascii=False)
                        elif isinstance(raw_cmd, str):
                            cmd_text = raw_cmd
                        else:
                            cmd_text = ""
                        for rel in extract_shell_recalled_l2_files(cmd_text, roots, default_cwd=default_cwd):
                            if rel not in recalled_seen:
                                recalled_seen.add(rel)
                                session.recalled_files.append(rel)
                continue
            if ptype != "message":
                continue
            role = payload.get("role")
            if role == "user":
                text = _message_text(payload.get("content"), "input_text")
                if not text:
                    continue
                timestamp = parse_timestamp(obj.get("timestamp"))
                if timestamp:
                    last_user_ts = timestamp
                if "TRIMEMORY_INTERNAL=1" in text or "AGY_MEMORY_INTERNAL=1" in text:
                    has_internal_guard = True
                if is_after_unignore(timestamp, unignored_at) and has_nomem_in_text(text):
                    session.has_nomem = True
                if first_user:
                    first_user = False
                    if structural_skip is None and is_exec and any(
                        marker in text for marker in self.config.ingest.codex_delegated_markers
                    ):
                        structural_skip = "codex_headless_exec"
                if structural_skip is None:
                    if current is not None:
                        current.assistant_text = _finalize_codex_turn(assistant_messages)
                        session.turns.append(current)
                    current = CanonicalTurn(text, "", timestamp)
                    assistant_messages = []
            elif role == "assistant" and structural_skip is None and current is not None:
                text = _message_text(payload.get("content"), "output_text")
                if text:
                    phase = str(payload.get("phase") or "")
                    assistant_messages.append((text, phase))
        if structural_skip is not None:
            session.skip_reason = structural_skip
            session.turns = []
        elif current is not None:
            current.assistant_text = _finalize_codex_turn(assistant_messages)
            session.turns.append(current)
        if session.has_nomem or has_internal_guard:
            session.recalled_files = []
        return session

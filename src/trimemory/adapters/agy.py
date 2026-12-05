from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from trimemory.models import CanonicalSession, CanonicalTurn
from .base import (
    SessionAdapter,
    _shorten,
    extract_shell_recalled_l2_files,
    has_nomem_in_text,
    is_after_unignore,
    iter_jsonl,
    memory_root_prefixes,
    normalize_recalled_l2_path,
    parse_timestamp,
    register_adapter,
    resolve_git_worktree_root,
)

_HOME_NOISE_DIRS = frozenset({".gemini", ".codex", ".local", ".cache"})
_SYSTEM_NOISE_PREFIXES = (
    "/tmp",
    "/private/tmp",
    "/var/folders",
    "/private/var/folders",
    "/System",
    "/Library",
    "/usr",
    "/opt/homebrew",
)
_WORKSPACE_ROOT_RE = re.compile(r"^(.*/workspace/(?:code|doc)/[^/]+)(?:/|$)")
_CD_RE = re.compile(r"(?:^|[;&|]\s*)\s*cd\s+((?:'[^']+'|\"[^\"]+\"|[^\s;&|]+))")
_WS_CMD_PATH_RE = re.compile(r"/[^\s'\";&|]*/workspace/(?:code|doc)/[^/\s'\";&|]+")
_PRIMARY_WS_KEYS = frozenset({"cwd", "workdir", "workingdirectory", "targetdirectory", "workspace", "projectroot"})
_SECONDARY_WS_KEYS = frozenset({
    "path",
    "absolutepath",
    "targetfile",
    "file",
    "filepath",
    "searchpath",
    "searchdirectory",
    "directorypath",
    "directory",
})
_CMD_WS_KEYS = frozenset({"commandline", "command", "cmd"})
_WRITE_OR_EDIT_TOOLS = frozenset({
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "delete_file",
})
_ARTIFACT_EDIT_TOOLS = frozenset({
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
})
_READ_TOOLS = frozenset({"read_file", "view_file", "view_file_outline", "view_code_item"})
_READ_PATH_KEYS = frozenset({"path", "absolutepath", "targetfile", "file", "filepath"})
_SHELL_TOOLS = frozenset({"run_command", "bash", "shell", "exec_command"})
_SWARM_TOOLS = frozenset({"swarm", "read_board", "post_message", "swarm_wait"})
_STEP_OUTPUT_PTR_RE = re.compile(
    r"(?:file://)?(/[^\s\"'<>()]+?/\.system_generated/steps/[^\s\"'<>()]+/output\.txt)"
)
_SWARM_BOARD_BUDGET = 3000


def _internal_path(path: Path) -> bool:
    for parts in (path.expanduser().absolute().parts, path.resolve().parts):
        if any(parts[i:i + 3] == (".gemini", "antigravity-cli", "brain") for i in range(len(parts) - 2)):
            return True
    return False


def _has_git_marker(path: Path, stop_root: Path) -> bool:
    cur = path
    while True:
        try:
            if (cur / ".git").exists():
                return True
        except OSError:
            return False
        if cur == stop_root or cur.parent == cur:
            return False
        cur = cur.parent


def _is_under_prefix(norm_path: str, prefix: str) -> bool:
    if prefix == "/":
        return norm_path == "/"
    return norm_path == prefix or norm_path.startswith(prefix + "/")


def _has_worktree_marker(parts: tuple[str, ...]) -> bool:
    for i in range(len(parts) - 1):
        if parts[i:i + 2] == (".codex", "worktrees"):
            return True
        if i + 2 < len(parts) and parts[i:i + 3] == (".gemini", "antigravity", "worktrees"):
            return True
    return False


def _is_noise_workspace(path: str) -> bool:
    raw = (path or "").strip()
    if not raw:
        return True
    expanded = os.path.expanduser(raw)
    if not expanded.startswith("/"):
        return True
    norm = os.path.normpath(expanded)
    if norm == "/":
        return True
    if _has_worktree_marker(Path(norm).parts):
        main_repo = resolve_git_worktree_root(norm)
        if main_repo and main_repo != norm:
            return _is_noise_workspace(main_repo)
        return True
    candidates = [norm]
    try:
        resolved = str(Path(norm).resolve())
        if resolved not in candidates:
            candidates.append(resolved)
    except OSError:
        pass
    home_trimemory = os.path.normpath(str(Path.home() / ".trimemory"))
    # Evaluate ~/.trimemory before system temp prefixes so sandboxed HOME tests with a .git repo work.
    for cand in candidates:
        cand_path = Path(cand)
        parts = cand_path.parts
        if _is_under_prefix(cand, home_trimemory) or ".trimemory" in parts:
            if _is_under_prefix(cand, home_trimemory):
                am_root = Path(home_trimemory)
            else:
                idx = parts.index(".trimemory")
                am_root = Path(*parts[:idx + 1])
            return not _has_git_marker(cand_path, am_root)
    home_expanded = Path.home().expanduser()
    home_roots = {os.path.normpath(str(home_expanded))}
    try:
        home_roots.add(os.path.normpath(str(home_expanded.resolve())))
    except OSError:
        pass
    for cand in candidates:
        parts = Path(cand).parts
        if any(part in _HOME_NOISE_DIRS for part in parts):
            return True
        under_sandbox_home = any(
            h != "/" and cand != h and _is_under_prefix(cand, h)
            for h in home_roots
        )
        if not under_sandbox_home and any(_is_under_prefix(cand, prefix) for prefix in _SYSTEM_NOISE_PREFIXES):
            return True
    return False


def _normalize_workspace_candidate(candidate: str) -> str:
    raw = (candidate or "").strip()
    if not raw:
        return ""
    expanded = os.path.expanduser(raw)
    if not expanded.startswith("/"):
        return ""
    norm = os.path.normpath(expanded)
    if _has_worktree_marker(Path(norm).parts):
        wt_main = resolve_git_worktree_root(norm)
        if not wt_main:
            return ""
        norm = os.path.normpath(wt_main)
    match = _WORKSPACE_ROOT_RE.match(norm)
    if match:
        root = match.group(1)
    else:
        path = Path(norm)
        if (path.suffix and not path.is_dir()) or path.is_file():
            path = path.parent
        if path.exists() and not _is_noise_workspace(str(path)):
            home_norm = os.path.normpath(str(Path.home()))
            cur = path
            for _ in range(6):
                cur_str = str(cur)
                if cur_str in ("/", home_norm) or _is_noise_workspace(cur_str):
                    break
                try:
                    if (cur / ".git").exists():
                        path = cur
                        break
                except OSError:
                    break
                if cur.parent == cur:
                    break
                cur = cur.parent
        root = str(path)
    return "" if _is_noise_workspace(root) else root


def _parse_call_args(call: dict[str, Any]) -> dict[str, Any] | None:
    args = call.get("args", call.get("arguments", {}))
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return None
    return args if isinstance(args, dict) else None


def _collect_workspace_signals(
    calls: object,
    scores: dict[str, int],
    first_seen: dict[str, int],
    seq_counter: list[int],
) -> None:
    if not isinstance(calls, list):
        return
    for call in calls:
        if not isinstance(call, dict):
            continue
        args = _parse_call_args(call)
        if not args:
            continue
        call_weights: dict[str, int] = {}
        for key, value in args.items():
            if not isinstance(value, str):
                continue
            lower = key.lower()
            if lower in _CMD_WS_KEYS:
                for match in _CD_RE.finditer(value):
                    try:
                        tokens = shlex.split(match.group(1))
                    except ValueError:
                        tokens = []
                    for token in tokens:
                        ws = _normalize_workspace_candidate(token)
                        if ws:
                            call_weights[ws] = max(call_weights.get(ws, 0), 2)
                for raw_path in _WS_CMD_PATH_RE.findall(value):
                    ws = _normalize_workspace_candidate(raw_path)
                    if ws:
                        call_weights[ws] = max(call_weights.get(ws, 0), 2)
            elif lower in _PRIMARY_WS_KEYS:
                ws = _normalize_workspace_candidate(value)
                if ws:
                    call_weights[ws] = max(call_weights.get(ws, 0), 2)
            elif lower in _SECONDARY_WS_KEYS:
                ws = _normalize_workspace_candidate(value)
                if ws:
                    call_weights[ws] = max(call_weights.get(ws, 0), 1)
        for ws, weight in call_weights.items():
            scores[ws] = scores.get(ws, 0) + weight
            if ws not in first_seen:
                first_seen[ws] = seq_counter[0]
                seq_counter[0] += 1


def _select_dominant_workspace(scores: dict[str, int], first_seen: dict[str, int]) -> str:
    if not scores:
        return ""
    home_norm = os.path.normpath(str(Path.home()))

    def rank(ws: str) -> tuple[bool, int, bool, int]:
        is_bare_home = ws == home_norm or bool(re.fullmatch(r"/(?:Users|home)/[^/]+", ws))
        is_project_root = bool(_WORKSPACE_ROOT_RE.fullmatch(ws))
        return (not is_bare_home, scores[ws], is_project_root, -first_seen[ws])

    return max(scores, key=rank)


def _workspace_from_calls(calls: object) -> str:
    scores: dict[str, int] = {}
    first_seen: dict[str, int] = {}
    _collect_workspace_signals(calls, scores, first_seen, [0])
    return _select_dominant_workspace(scores, first_seen)


def _extract_exit_plan_text(calls: object) -> list[str]:
    if not isinstance(calls, list):
        return []
    plans: list[str] = []
    for call in calls:
        if not isinstance(call, dict):
            continue
        name = str(call.get("name") or "").strip().lower()
        if name not in ("exit_plan_mode", "exitplanmode"):
            continue
        raw_args = call.get("args", call.get("arguments", {}))
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args)
            except ValueError:
                if raw_args.strip():
                    plans.append(raw_args.strip())
                continue
        else:
            args = raw_args
        if not isinstance(args, dict):
            continue
        picked = ""
        for key in ("plan", "plancontent", "plan_content", "content", "summary", "markdown", "text", "body"):
            for k, v in args.items():
                if isinstance(k, str) and k.lower() == key and isinstance(v, str) and v.strip():
                    picked = v.strip()
                    break
            if picked:
                break
        if not picked:
            str_vals = [v.strip() for v in args.values() if isinstance(v, str) and v.strip()]
            if str_vals:
                picked = max(str_vals, key=len)
        if picked:
            plans.append(picked)
    return plans


def _collect_recalled_signals(
    calls: object,
    roots: tuple[str, ...],
    out: list[str],
    seen: set[str],
    *,
    default_cwd: str = "",
) -> None:
    if not isinstance(calls, list) or not roots:
        return
    for call in calls:
        if not isinstance(call, dict):
            continue
        tool_name = str(call.get("name") or "").strip().lower()
        if tool_name in _WRITE_OR_EDIT_TOOLS:
            continue
        args = _parse_call_args(call)
        if not args:
            continue
        call_cwd = default_cwd
        for k, v in args.items():
            if isinstance(k, str) and isinstance(v, str) and k.lower() in _PRIMARY_WS_KEYS and v.strip():
                call_cwd = v.strip()
                break
        if tool_name in _READ_TOOLS:
            for key, value in args.items():
                if isinstance(key, str) and isinstance(value, str) and key.lower() in _READ_PATH_KEYS:
                    rel = normalize_recalled_l2_path(value, roots, base_dir=call_cwd)
                    if rel and rel not in seen:
                        seen.add(rel)
                        out.append(rel)
        elif tool_name in _SHELL_TOOLS:
            for key, value in args.items():
                if isinstance(key, str) and isinstance(value, str) and key.lower() in _CMD_WS_KEYS:
                    for rel in extract_shell_recalled_l2_files(value, roots, default_cwd=call_cwd):
                        if rel not in seen:
                            seen.add(rel)
                            out.append(rel)


def _extract_turn_artifact_paths(calls: object, conv_dir: Path) -> list[Path]:
    if not isinstance(calls, list):
        return []
    try:
        conv_resolved = conv_dir.resolve()
    except OSError:
        return []
    paths: list[Path] = []
    for call in calls:
        if not isinstance(call, dict):
            continue
        tool_name = str(call.get("name") or "").strip().lower()
        if tool_name not in _ARTIFACT_EDIT_TOOLS:
            continue
        args = _parse_call_args(call)
        if not args:
            continue
        meta = next(
            (v for k, v in args.items() if isinstance(k, str) and k.lower() == "artifactmetadata"),
            None,
        )
        if not isinstance(meta, dict):
            continue
        user_facing = next(
            (v for k, v in meta.items() if isinstance(k, str) and k.lower() == "userfacing"),
            True,
        )
        if user_facing is False:
            continue
        raw_target = next(
            (
                v for k, v in args.items()
                if isinstance(k, str) and k.lower() in ("path", "targetfile") and isinstance(v, str) and v.strip()
            ),
            "",
        )
        if not raw_target:
            continue
        cand = Path(raw_target.strip()).expanduser()
        if cand.suffix.lower() != ".md" or cand.is_symlink():
            continue
        try:
            if not cand.is_file() or cand.resolve().parent != conv_resolved:
                continue
        except OSError:
            continue
        paths.append(cand)
    return paths


def _is_link_audit_retry_message(text: str) -> bool:
    low = (text or "").lower()
    return (
        "link check failed" in low
        or "检测到以下本地链接锚点有误" in text
        or "严禁重复输出前文内容" in text
    )


def _parse_board_messages_text(raw_text: str) -> list[dict[str, Any]]:
    if not raw_text or '"messages"' not in raw_text:
        return []
    candidates: list[str] = []
    for line in reversed(raw_text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and '"messages"' in stripped:
            candidates.append(stripped)
    idx = raw_text.find('{"messages"')
    if idx >= 0:
        candidates.append(raw_text[idx:].strip())
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except ValueError:
            continue
        if not isinstance(obj, dict) or not isinstance(obj.get("messages"), list):
            continue
        valid: list[dict[str, Any]] = []
        for item in obj["messages"]:
            if (
                isinstance(item, dict)
                and isinstance(item.get("seq"), int)
                and isinstance(item.get("agent"), str)
                and isinstance(item.get("text"), str)
            ):
                valid.append(item)
        return valid
    return []


def _extract_board_messages_from_step(obj: dict[str, Any], conv_dir: Path) -> list[dict[str, Any]]:
    texts: list[str] = []
    for key in ("content", "output", "result", "tool_response"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            texts.append(val)
        elif isinstance(val, (dict, list)):
            dumped = json.dumps(val, ensure_ascii=False)
            if '"messages"' in dumped:
                texts.append(dumped)
    if not texts:
        return []
    try:
        sys_gen_root = os.path.normpath(str((conv_dir / ".system_generated").resolve()))
    except OSError:
        sys_gen_root = ""
    expanded_texts: list[str] = []
    for text in texts:
        if sys_gen_root:
            for match in _STEP_OUTPUT_PTR_RE.finditer(text):
                cand = Path(unquote(match.group(1)))
                try:
                    if cand.is_symlink() or not cand.is_file():
                        continue
                    resolved = os.path.normpath(str(cand.resolve()))
                    if not _is_under_prefix(resolved, sys_gen_root):
                        continue
                    full_body = cand.read_text(encoding="utf-8", errors="replace")
                    if full_body:
                        expanded_texts.append(full_body)
                except OSError:
                    continue
        expanded_texts.append(text)
    for body in expanded_texts:
        msgs = _parse_board_messages_text(body)
        if msgs:
            return msgs
    return []


def _build_swarm_board_digest(
    board_by_seq: dict[int, dict[str, Any]],
    last_nonempty_batch: list[dict[str, Any]],
    budget: int = _SWARM_BOARD_BUDGET,
) -> str:
    if budget <= 0 or (not board_by_seq and not last_nonempty_batch):
        return ""
    merged: dict[int, dict[str, Any]] = dict(board_by_seq)
    for item in last_nonempty_batch:
        merged[int(item["seq"])] = item
    deliverables: list[dict[str, Any]] = []
    for seq in sorted(merged):
        msg = merged[seq]
        if msg.get("kind") == "brief":
            continue
        agent = str(msg.get("agent") or "").strip()
        if not agent or agent in ("coordinator", "monitor"):
            continue
        body = str(msg.get("text") or "").strip()
        if not body or has_nomem_in_text(body):
            continue
        deliverables.append({"seq": seq, "agent": agent, "text": body})
    if not deliverables:
        return ""
    coord_reports = [m for m in reversed(deliverables) if "@coordinator" in m["text"]]
    latest_by_agent: dict[str, dict[str, Any]] = {}
    for m in deliverables:
        latest_by_agent[m["agent"]] = m
    selected: list[dict[str, Any]] = []
    seen_seqs: set[int] = set()
    for m in coord_reports:
        if m["seq"] not in seen_seqs:
            seen_seqs.add(m["seq"])
            selected.append(m)
    for seq_m in sorted(latest_by_agent.values(), key=lambda x: x["seq"]):
        if seq_m["seq"] not in seen_seqs:
            seen_seqs.add(seq_m["seq"])
            selected.append(seq_m)
    header = "[Swarm Board Digest]\n"
    if budget <= len(header):
        return _shorten(header.strip(), budget)
    body_budget = budget - len(header)
    formatted_chunks: list[str] = []
    used = 0
    for idx, item in enumerate(selected):
        entry = f"[#{item['seq']} @{item['agent']}] {item['text']}"
        sep = 2 if formatted_chunks else 0
        remaining = body_budget - used - sep
        if remaining <= 40:
            break
        if len(entry) <= remaining:
            formatted_chunks.append(entry)
            used += sep + len(entry)
        else:
            if idx == 0 or not formatted_chunks:
                formatted_chunks.append(_shorten(entry, remaining))
                used = body_budget
            elif remaining >= 160:
                formatted_chunks.append(_shorten(entry, remaining))
                used = body_budget
            break
    if not formatted_chunks:
        return ""
    return header + "\n\n".join(formatted_chunks)


def _finalize_agy_turn(
    steps: list[dict[str, Any]],
    artifacts: list[str] | None = None,
    swarm_digest: str = "",
) -> str:
    preferred_idx = -1
    fallback_idx = -1
    for idx, step in enumerate(steps):
        if step["content"]:
            fallback_idx = idx
            if not step["has_tools"]:
                preferred_idx = idx
    chosen_idx = preferred_idx if preferred_idx >= 0 else fallback_idx
    final_text = steps[chosen_idx]["content"] if chosen_idx >= 0 else ""
    final_phase = int(steps[chosen_idx].get("phase", 0)) if chosen_idx >= 0 else 0
    must_keep: list[str] = []
    seen_must: set[str] = set()
    for step in steps:
        for plan in step["plans"]:
            if plan and plan != final_text and plan not in final_text and plan not in seen_must:
                seen_must.add(plan)
                must_keep.append(plan)
    pre_wakeup_parts: list[str] = []
    chosen_after_link_audit = bool(steps[chosen_idx].get("after_link_audit")) if chosen_idx >= 0 else False
    for idx, step in enumerate(steps):
        if idx == chosen_idx or step["has_tools"] or len(step["content"]) < 300:
            continue
        is_prior_phase = int(step.get("phase", 0)) < final_phase
        is_short_link_patch = (
            chosen_after_link_audit
            and idx < chosen_idx
            and len(final_text) < 400
            and len(final_text) < len(step["content"]) * 0.5
        )
        if is_prior_phase or is_short_link_patch:
            text = step["content"]
            if text != final_text and text not in final_text and text not in seen_must:
                seen_must.add(text)
                pre_wakeup_parts.append(text)
    if pre_wakeup_parts:
        must_keep.append(_shorten("\n\n".join(pre_wakeup_parts), 2000))
    for art in artifacts or []:
        if art and art != final_text and art not in final_text and art not in seen_must:
            seen_must.add(art)
            must_keep.append(art)
    clean_swarm_digest = (
        _shorten(swarm_digest, _SWARM_BOARD_BUDGET)
        if swarm_digest and swarm_digest != final_text and swarm_digest not in final_text
        else ""
    )
    if len(final_text) >= 200:
        prefix_blocks: list[str] = []
        if must_keep:
            prefix_blocks.append(_shorten("\n\n".join(must_keep), 2500))
        if clean_swarm_digest:
            prefix_blocks.append(clean_swarm_digest)
        if not prefix_blocks:
            return final_text
        return "\n\n".join(prefix_blocks) + "\n\n" + final_text
    primary_excerpts: list[str] = []
    thinking_excerpts: list[str] = []
    seen: set[str] = set()
    for step in steps:
        for plan in step["plans"]:
            if plan and plan != final_text and plan not in seen:
                seen.add(plan)
                primary_excerpts.append(plan)
    for art in artifacts or []:
        if art and art != final_text and art not in seen:
            seen.add(art)
            primary_excerpts.append(art)
    for idx, step in enumerate(steps):
        if idx != chosen_idx and len(step["content"]) >= 300:
            text = step["content"]
            if text != final_text and text not in seen:
                seen.add(text)
                primary_excerpts.append(text)
        thinking = step["thinking"]
        if len(thinking) >= 300 and thinking != final_text and thinking not in seen:
            seen.add(thinking)
            thinking_excerpts.append(thinking)
    excerpts = primary_excerpts if primary_excerpts else thinking_excerpts
    prefix_parts: list[str] = []
    if excerpts:
        prefix_parts.append(_shorten("\n\n".join(excerpts), 2000))
    if clean_swarm_digest:
        prefix_parts.append(clean_swarm_digest)
    if not prefix_parts:
        return final_text
    bounded = "\n\n".join(prefix_parts)
    if not final_text:
        return bounded
    return bounded + "\n\n" + final_text


@register_adapter
class AGYAdapter(SessionAdapter):
    name = "agy"

    def _resolve_clean_root(self) -> Path | None:
        configured_root = os.environ.get("TRIMEMORY_AGY_BRAIN_DIR", "").strip() or self.config.ingest.agy_brain_dir
        if configured_root and _internal_path(Path(configured_root)):
            return None
        root = self.config.ingest.resolve_agy_brain_dir()
        if _internal_path(root) or not root.is_dir():
            return None
        return root

    def discover_files(self) -> list[tuple[str, Path, float]]:
        root = self._resolve_clean_root()
        if root is None:
            return []
        files = []
        for conv in sorted(root.iterdir()):
            logs = conv / ".system_generated" / "logs"
            path = logs / "transcript_full.jsonl"
            if not path.is_file():
                path = logs / "transcript.jsonl"
            if path.is_file() and not _internal_path(path):
                files.append(("agy:" + conv.name, path, path.stat().st_mtime))
        return files

    def find_session_file(self, session_key: str) -> Path | None:
        if session_key.startswith("agy:"):
            conv_id = session_key[4:].strip()
        elif ":" in session_key:
            return None
        else:
            conv_id = session_key.strip()
        if not conv_id or "/" in conv_id or "\\" in conv_id or conv_id in (".", ".."):
            return None
        root = self._resolve_clean_root()
        if root is None:
            return None
        conv_dir = root / conv_id
        try:
            if conv_dir.resolve().parent != root.resolve():
                return None
        except OSError:
            return None
        logs = conv_dir / ".system_generated" / "logs"
        for filename in ("transcript_full.jsonl", "transcript.jsonl"):
            candidate = logs / filename
            if candidate.is_file() and not _internal_path(candidate):
                return candidate
        return None

    def parse_session(self, path: Path, *, unignored_at: float = 0.0) -> CanonicalSession:
        path = Path(path)
        conv_dir = path.parent.parent.parent
        raw_id = conv_dir.name
        session = CanonicalSession("agy:" + raw_id, self.name, raw_id, "", str(path), path.stat().st_mtime)
        if _internal_path(path):
            session.skip_reason = "agy_headless_exec"
            return session
        roots = memory_root_prefixes(getattr(self, "memory_home", None))
        recalled_seen: set[str] = set()
        pending_turns: list[tuple[CanonicalTurn, list[dict[str, Any]], list[Path], str]] = []
        current = None
        planner_steps: list[dict[str, Any]] = []
        turn_artifacts: list[Path] = []
        turn_has_model_activity = False
        turn_phase = 0
        pending_async_wakeup = False
        pending_link_audit_retry = False
        turn_has_swarm = False
        pending_read_board = False
        turn_board_by_seq: dict[int, dict[str, Any]] = {}
        turn_last_board_batch: list[dict[str, Any]] = []
        ws_scores: dict[str, int] = {}
        ws_first_seen: dict[str, int] = {}
        ws_seq = [0]
        has_user_step = False
        last_sys_ts = 0.0
        subagent_private_or_internal = False

        def flush_current_turn() -> None:
            if current is None:
                return
            digest = (
                _build_swarm_board_digest(turn_board_by_seq, turn_last_board_batch)
                if turn_has_swarm
                else ""
            )
            pending_turns.append((current, planner_steps, turn_artifacts, digest))

        for obj in iter_jsonl(path):
            kind = obj.get("type")
            if obj.get("source") == "USER_EXPLICIT" or kind == "USER_INPUT":
                has_user_step = True
                text = obj.get("content", "")
                text = text if isinstance(text, str) else ""
                match = re.search(r"<USER_REQUEST>(.*)</USER_REQUEST>", text, re.DOTALL | re.IGNORECASE)
                text = (match.group(1) if match else text).strip()
                timestamp = parse_timestamp(obj.get("created_at", obj.get("timestamp")))
                if is_after_unignore(timestamp, unignored_at) and has_nomem_in_text(text):
                    session.has_nomem = True
                if current is not None and not turn_has_model_activity:
                    same_epoch = (not unignored_at) or (
                        bool(current.timestamp and current.timestamp > unignored_at)
                        == bool(timestamp and timestamp > unignored_at)
                    )
                    if same_epoch:
                        if text:
                            current.user_text = (current.user_text + "\n\n" + text).strip() if current.user_text else text
                        if timestamp:
                            current.timestamp = timestamp
                        continue
                flush_current_turn()
                current = CanonicalTurn(text, "", timestamp)
                planner_steps = []
                turn_artifacts = []
                turn_has_model_activity = False
                turn_phase = 0
                pending_async_wakeup = False
                pending_link_audit_retry = False
                turn_has_swarm = False
                pending_read_board = False
                turn_board_by_seq = {}
                turn_last_board_batch = []
            elif kind == "SYSTEM_MESSAGE":
                sys_ts = parse_timestamp(obj.get("created_at", obj.get("timestamp")))
                if sys_ts:
                    last_sys_ts = sys_ts
                sys_text = obj.get("content", "")
                sys_text = sys_text if isinstance(sys_text, str) else ""
                if not has_user_step:
                    if "TRIMEMORY_INTERNAL=1" in sys_text or "AGY_MEMORY_INTERNAL=1" in sys_text:
                        subagent_private_or_internal = True
                    if is_after_unignore(sys_ts, unignored_at) and has_nomem_in_text(sys_text):
                        subagent_private_or_internal = True
                elif current is not None and planner_steps:
                    if _is_link_audit_retry_message(sys_text):
                        pending_link_audit_retry = True
                    else:
                        pending_async_wakeup = True
            elif kind == "PLANNER_RESPONSE":
                tool_calls = obj.get("tool_calls")
                _collect_workspace_signals(tool_calls, ws_scores, ws_first_seen, ws_seq)
                current_ws_hint = _select_dominant_workspace(ws_scores, ws_first_seen)
                if current is not None:
                    turn_has_model_activity = True
                    if pending_async_wakeup:
                        turn_phase += 1
                        pending_async_wakeup = False
                    if isinstance(tool_calls, list):
                        called_names = {
                            str(tc.get("name") or "").strip().lower()
                            for tc in tool_calls
                            if isinstance(tc, dict)
                        }
                        if called_names & _SWARM_TOOLS:
                            turn_has_swarm = True
                        pending_read_board = "read_board" in called_names
                    else:
                        pending_read_board = False
                    if (not unignored_at) or (bool(current.timestamp) and current.timestamp > unignored_at):
                        _collect_recalled_signals(
                            tool_calls,
                            roots,
                            session.recalled_files,
                            recalled_seen,
                            default_cwd=current_ws_hint,
                        )
                        turn_artifacts.extend(_extract_turn_artifact_paths(tool_calls, conv_dir))
                    raw_content = obj.get("content")
                    raw_thinking = obj.get("thinking")
                    content = raw_content.strip() if isinstance(raw_content, str) else ""
                    thinking = raw_thinking.strip() if isinstance(raw_thinking, str) else ""
                    plans = _extract_exit_plan_text(tool_calls)
                    if content or thinking or plans:
                        planner_steps.append({
                            "content": content,
                            "thinking": thinking,
                            "has_tools": bool(tool_calls),
                            "plans": plans,
                            "phase": turn_phase,
                            "after_link_audit": pending_link_audit_retry,
                        })
                        if content and not tool_calls:
                            pending_link_audit_retry = False
                else:
                    step_ts = parse_timestamp(obj.get("created_at", obj.get("timestamp"))) or last_sys_ts
                    if bool(step_ts) and ((not unignored_at) or step_ts > unignored_at):
                        _collect_recalled_signals(
                            tool_calls,
                            roots,
                            session.recalled_files,
                            recalled_seen,
                            default_cwd=current_ws_hint,
                        )
            elif kind in ("GENERIC", "TOOL_RESPONSE") and current is not None and pending_read_board:
                turn_has_model_activity = True
                if (not unignored_at) or (bool(current.timestamp) and current.timestamp > unignored_at):
                    board_msgs = _extract_board_messages_from_step(obj, conv_dir)
                    if board_msgs:
                        turn_has_swarm = True
                        turn_last_board_batch = board_msgs
                        for bmsg in board_msgs:
                            turn_board_by_seq[int(bmsg["seq"])] = bmsg
        session.workspace = _select_dominant_workspace(ws_scores, ws_first_seen)
        if not has_user_step:
            session.skip_reason = "agy_subagent"
            if session.has_nomem or subagent_private_or_internal:
                session.recalled_files = []
            return session
        flush_current_turn()
        last_turn_by_art: dict[Path, int] = {}
        for t_idx, (_, _, t_arts, _) in enumerate(pending_turns):
            for art_path in t_arts:
                try:
                    last_turn_by_art[art_path.resolve()] = t_idx
                except OSError:
                    continue
        art_cache: dict[Path, str] = {}
        for resolved_art in last_turn_by_art:
            try:
                body = resolved_art.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                body = ""
            if body:
                art_cache[resolved_art] = f"[Artifact: {resolved_art.name}]\n{_shorten(body, 2000)}"
        for t_idx, (turn, steps, t_arts, s_digest) in enumerate(pending_turns):
            turn_art_texts: list[str] = []
            seen_turn_arts: set[Path] = set()
            for art_path in t_arts:
                try:
                    resolved_art = art_path.resolve()
                except OSError:
                    continue
                if last_turn_by_art.get(resolved_art) == t_idx and resolved_art not in seen_turn_arts:
                    seen_turn_arts.add(resolved_art)
                    rendered = art_cache.get(resolved_art)
                    if rendered:
                        turn_art_texts.append(rendered)
            turn.assistant_text = _finalize_agy_turn(steps, artifacts=turn_art_texts, swarm_digest=s_digest)
            session.turns.append(turn)
        if session.has_nomem:
            session.recalled_files = []
        return session

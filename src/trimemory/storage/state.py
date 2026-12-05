from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from ..config import resolve_memory_home

_LEGACY_SESSION_KEYS = (
    "conversationId",
    "lastExtractedAt",
    "timerPid",
    "transcriptPath",
    "lastUpdatedAt",
    "lastResult",
    "lastNoteFile",
    "lastStepCount",
    "workspacePaths",
    "ignoredReason",
    "ignoreReason",
    "ignoredAt",
    "unignoredAt",
)


def source_file_aliases(value: str, memory_home: Path | None = None) -> set[str]:
    """Normalize legacy filenames without resolving or reading their targets."""
    if not value.strip():
        return set()
    clean = os.path.normpath(value.strip())
    if memory_home is not None and os.path.isabs(clean):
        try:
            clean = str(Path(clean).relative_to(memory_home))
        except ValueError:
            pass
    for old, new in (("rollout_summaries/", "rollouts/"), ("skills/", "runbooks/")):
        if clean.startswith(old):
            clean = new + clean[len(old):]
    return {clean, "notes/" + clean, "rollouts/" + clean} if "/" not in clean else {clean}


def session_source_path(entry: dict[str, Any]) -> str:
    return str(entry.get("source_path") or entry.get("transcriptPath") or "").strip()


def resolve_record_session(record: Any, sessions: list[dict[str, Any]],
                           memory_home: Path | None = None) -> dict[str, Any] | None:
    """Resolve identity first, then literal version prefixes, transcript, and unique file aliases."""
    values = record if isinstance(record, dict) else vars(record)
    rid = str(values.get("id") or "")
    rid_prefix, rid_sep, rid_raw = rid.partition(":")
    rid_agent = rid_prefix if (rid_sep and rid_prefix in ("agy", "codex")) else str(values.get("source_agent") or "")
    transcript = str(values.get("transcript_path") or "").strip()
    files = source_file_aliases(str(values.get("source_file") or ""), memory_home)
    buckets: list[list[dict[str, Any]]] = [[], [], [], []]
    for entry in sessions:
        key = str(entry.get("session_key") or "")
        key_prefix, key_sep, raw_key = key.partition(":")
        if not key_sep:
            raw_key = key
        agent = str(entry.get("source_agent") or (key_prefix if key_sep and key_prefix in ("agy", "codex") else ""))
        agent_conflict = bool(rid_agent and agent and rid_agent != agent)
        keys = {key, str(entry.get("record_id") or "")}
        if not agent_conflict:
            keys.add(raw_key)
        if key and ":" not in key and agent:
            keys.add(agent + ":" + key)
        if rid and (rid in keys or (not agent_conflict and rid_sep and rid_raw == raw_key and not key_sep)):
            buckets[0].append(entry)
        prefixes = {key, agent + ":" + key if key and ":" not in key and agent else ""}
        prefix_hit = any(prefix and rid.startswith(prefix + "@") for prefix in prefixes)
        if not prefix_hit and not agent_conflict and key and ":" not in key and rid_sep and rid_raw.startswith(key + "@"):
            prefix_hit = True
        if prefix_hit:
            buckets[1].append(entry)
        if transcript and transcript == session_source_path(entry):
            buckets[2].append(entry)
        entry_files = source_file_aliases(str(entry.get("source_file") or entry.get("lastNoteFile") or ""), memory_home)
        if files & entry_files:
            buckets[3].append(entry)
    matches = next((items for items in buckets if items), [])
    if not matches:
        return None
    if len(matches) == 1:
        return dict(matches[0])
    non_empty_paths = {session_source_path(entry) for entry in matches if session_source_path(entry)}
    raw_keys = {str(entry.get("session_key") or "").split(":", 1)[-1] for entry in matches if entry.get("session_key")}
    agents = {
        str(entry.get("source_agent") or (str(entry.get("session_key") or "").split(":", 1)[0] if ":" in str(entry.get("session_key") or "") else ""))
        for entry in matches
    }
    agents.discard("")
    same_identity = (
        len(non_empty_paths) <= 1
        and len(agents) <= 1
        and (len(non_empty_paths) == 1 or len(raw_keys) == 1)
    )
    if same_identity:
        # Duplicate aliases for the same session must retain any opt-out and keep known source_path/unignored_at.
        chosen = dict(next((entry for entry in matches if entry.get("ignored")), matches[0]))
        if not session_source_path(chosen) and non_empty_paths:
            chosen["source_path"] = next(iter(non_empty_paths))
        if not chosen.get("source_agent") and agents:
            chosen["source_agent"] = next(iter(agents))
        if not chosen.get("ignored"):
            max_unignored = max((_safe_float(entry.get("unignored_at")) for entry in matches), default=0.0)
            if max_unignored > _safe_float(chosen.get("unignored_at")):
                chosen["unignored_at"] = max_unignored
        return chosen
    return None


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def rotate_log_file(path: Path | str, max_bytes: int = 1_048_576) -> bool:
    """Copy-truncate `path` into `<path>.1` when size exceeds `max_bytes`, preserving its inode."""
    target = Path(path)
    try:
        if not target.is_file() or target.stat().st_size <= max_bytes:
            return False
    except OSError:
        return False
    backup = target.with_name(target.name + ".1")
    fd, tmp_name = tempfile.mkstemp(prefix="." + backup.name + ".", suffix=".tmp", dir=str(target.parent))
    try:
        os.close(fd)
        shutil.copyfile(target, tmp_name)
        os.replace(tmp_name, backup)
        with target.open("r+b") as handle:
            handle.truncate(0)
            handle.flush()
            os.fsync(handle.fileno())
        return True
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def has_nomem_marker(text: str) -> bool:
    lines = []
    fence = None
    for line in text.splitlines(keepends=True):
        match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line.rstrip("\r\n"))
        if fence:
            if match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence) and not match.group(2).strip():
                fence = None
            continue
        if match:
            opener, info = match.group(1), match.group(2)
            # CommonMark: backtick fence info strings cannot contain backticks (else inline code).
            if opener[0] == "~" or "`" not in info:
                fence = opener
                continue
        lines.append(line)
    visible = re.sub(r"(`+)(?:(?!\1).)*?\1", " ", "".join(lines), flags=re.DOTALL)
    visible = re.sub(r"\]\(\s*<?#[^\s)>]+>?\s*\)", " ", visible)
    visible = re.sub(r"\bhref\s*=\s*([\"'])#[^\"']*\1", " ", visible, flags=re.IGNORECASE)
    return bool(re.search(r"(?<![\w/#?=&%])#(?:no-?mem(?:ory)?)(?![\w-])", visible, re.IGNORECASE))


class StateManager:
    def __init__(self, memory_home: str | Path | None = None, *, read_only: bool = False):
        self.memory_home = resolve_memory_home(memory_home)
        self.sync_dir = self.memory_home / "sync"
        if not read_only:
            self.sync_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.sync_dir / "state.json"

    @contextlib.contextmanager
    def lock(self, name: str = "state", timeout: float = 5.0) -> Iterator[None]:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in (".", ".."):
            raise ValueError("invalid lock name")
        self.sync_dir.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout
        with (self.sync_dir / (name + ".lock")).open("a+") as handle:
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("timed out acquiring lock: " + name)
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def load(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {"conversations": {}}
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("conversations", {}), dict):
            raise ValueError("invalid session state")
        data.setdefault("conversations", {})
        return data

    def save(self, data: dict[str, Any]) -> None:
        with self.lock():
            self._save_locked(data)

    def _save_locked(self, data: dict[str, Any]) -> None:
        _atomic_text(self.state_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")

    @staticmethod
    def _key(conversations: dict[str, Any], session_key: str) -> str:
        if session_key in conversations:
            return session_key
        prefix, sep, raw = session_key.partition(":")
        if sep and prefix in ("agy", "codex") and raw in conversations:
            existing = conversations.get(raw)
            existing_agent = str(existing.get("source_agent") or "") if isinstance(existing, dict) else ""
            if not existing_agent or existing_agent == prefix:
                return raw
        return session_key

    def get_session_state(self, session_key: str) -> dict[str, Any] | None:
        conversations = self.load()["conversations"]
        return conversations.get(self._key(conversations, session_key))

    def should_scan(self, session_key: str, mtime: float, *, idle_seconds: int = 7200,
                    now: float | None = None, sessions: dict[str, Any] | None = None) -> bool:
        if sessions is not None:
            state = sessions.get(self._key(sessions, session_key)) or {}
        else:
            state = self.get_session_state(session_key) or {}
        wm = float(state.get("last_extracted_mtime") or 0)
        # Legacy codex_memory_sync stored integer-second timestamps, truncating sub-second APFS mtimes.
        legacy_int = bool(
            state.get("legacy_integer_mtime")
            or ("lastExtractedAt" in state and wm == float(state.get("lastExtractedAt") or 0))
        )
        threshold = wm + 1.0 if (wm > 0 and legacy_int) else wm
        return (not state.get("ignored", False)
                and mtime > threshold
                and (time.time() if now is None else now) - mtime >= idle_seconds)

    def scan_retry_due(self, session_key: str, mtime: float, *, now: float | None = None,
                       sessions: dict[str, Any] | None = None) -> bool:
        """Do not let a failed version monopolize every bounded scan."""
        if sessions is not None:
            entry = sessions.get(self._key(sessions, session_key)) or {}
        else:
            entry = self.get_session_state(session_key) or {}
        if float(entry.get("scan_failure_mtime") or 0) != mtime:
            return True
        return (time.time() if now is None else now) >= float(entry.get("scan_retry_after") or 0)

    def mark_scan_failed(self, session_key: str, *, mtime: float, source_agent: str,
                         source_path: str, expected_unignored_at: float | None = None,
                         retryable: bool = False, retry_after_sec: float | None = None,
                         error: str = "", _state_locked: bool = False) -> None:
        if not _state_locked:
            with self.lock():
                self.mark_scan_failed(session_key, mtime=mtime, source_agent=source_agent,
                                      source_path=source_path, expected_unignored_at=expected_unignored_at,
                                      retryable=retryable, retry_after_sec=retry_after_sec,
                                      error=error, _state_locked=True)
            return
        data = self.load()
        sessions = data["conversations"]
        entry = sessions.setdefault(self._key(sessions, session_key), {})
        # A concurrent scan or privacy action may already have superseded this attempt.
        if (entry.get("ignored") or float(entry.get("last_extracted_mtime") or 0) >= mtime or
                (expected_unignored_at is not None and
                 float(entry.get("unignored_at") or 0) != expected_unignored_at)):
            return
        same_version = float(entry.get("scan_failure_mtime") or 0) == mtime
        failures = int(entry.get("scan_failure_count") or 0) + 1 if same_version else 1
        if retryable:
            if retry_after_sec is not None:
                delay = max(60.0, min(float(retry_after_sec), 3600.0))
            else:
                delay = float(min(300 * (2 ** min(failures - 1, 4)), 3600))
        else:
            delay = float(min(6 * 3600 * (2 ** min(failures - 1, 2)), 24 * 3600))
            if retry_after_sec is not None and float(retry_after_sec) > delay:
                delay = min(float(retry_after_sec), 24 * 3600.0)
        now_ts = time.time()
        entry.update(scan_failure_mtime=mtime, scan_failure_count=failures,
                     scan_retry_after=now_ts + delay, last_result="failed",
                     last_error_retryable=bool(retryable),
                     source_agent=source_agent, source_path=source_path)
        if error and error.strip():
            entry["last_error"] = error.strip()[:300]
            entry["last_failed_at"] = now_ts
        entry.pop("skip_reason", None)
        self._save_locked(data)

    @staticmethod
    def _clear_scan_failure(entry: dict[str, Any], mtime: float) -> None:
        if float(entry.get("scan_failure_mtime") or 0) <= mtime:
            for key in (
                "scan_failure_mtime",
                "scan_failure_count",
                "scan_retry_after",
                "last_error_retryable",
                "last_error",
                "last_failed_at",
            ):
                entry.pop(key, None)
        if float(entry.get("scan_window_mtime") or 0) <= mtime:
            for key in ("scan_window_mtime", "scan_done_windows"):
                entry.pop(key, None)

    @staticmethod
    def _apply_window_cache(
        entry: dict[str, Any],
        window_cache_updates: dict[str, dict[str, Any]] | None,
        valid_window_keys: set[str] | None,
    ) -> None:
        if window_cache_updates is None and valid_window_keys is None:
            return
        if valid_window_keys is not None and not valid_window_keys:
            entry.pop("scan_window_cache", None)
            return
        raw = entry.get("scan_window_cache")
        cache: dict[str, dict[str, Any]] = (
            {str(k): dict(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, dict)}
            if isinstance(raw, dict)
            else {}
        )
        if window_cache_updates:
            for k, v in window_cache_updates.items():
                if isinstance(k, str) and isinstance(v, dict):
                    cache[k] = dict(v)
        if valid_window_keys is not None:
            cache = {k: v for k, v in cache.items() if k in valid_window_keys}
        if cache:
            entry["scan_window_cache"] = cache
        else:
            entry.pop("scan_window_cache", None)

    def window_cache(self, session_key: str, *, expected_unignored_at: float | None = None) -> dict[str, dict[str, Any]]:
        """Return persisted per-window content hashes and outcomes for `session_key`."""
        entry = self.get_session_state(session_key) or {}
        if entry.get("ignored"):
            return {}
        if expected_unignored_at is not None and float(entry.get("unignored_at") or 0) != expected_unignored_at:
            return {}
        raw = entry.get("scan_window_cache")
        if not isinstance(raw, dict):
            return {}
        return {
            str(k): dict(v)
            for k, v in raw.items()
            if isinstance(k, str) and isinstance(v, dict)
        }

    def done_windows(self, session_key: str, mtime: float) -> set[str]:
        """Return completed window keys for `session_key` matching `mtime`."""
        entry = self.get_session_state(session_key) or {}
        if float(entry.get("scan_window_mtime") or 0) != mtime:
            return set()
        raw = entry.get("scan_done_windows") or []
        return {item for item in raw if isinstance(item, str) and item}

    def mark_window_done(self, session_key: str, window_key: str, *, mtime: float,
                         source_agent: str = "", source_path: str = "",
                         expected_unignored_at: float | None = None,
                         window_cache_updates: dict[str, dict[str, Any]] | None = None,
                         valid_window_keys: set[str] | None = None,
                         _state_locked: bool = False) -> None:
        """Persist completion of one turn window for `mtime` without advancing last_extracted_mtime."""
        if not window_key:
            return
        if not _state_locked:
            with self.lock():
                self.mark_window_done(session_key, window_key, mtime=mtime,
                                      source_agent=source_agent, source_path=source_path,
                                      expected_unignored_at=expected_unignored_at,
                                      window_cache_updates=window_cache_updates,
                                      valid_window_keys=valid_window_keys,
                                      _state_locked=True)
            return
        data = self.load()
        sessions = data["conversations"]
        entry = sessions.setdefault(self._key(sessions, session_key), {})
        if (entry.get("ignored") or float(entry.get("last_extracted_mtime") or 0) >= mtime or
                (expected_unignored_at is not None and
                 float(entry.get("unignored_at") or 0) != expected_unignored_at)):
            return
        if float(entry.get("scan_window_mtime") or 0) != mtime:
            entry["scan_window_mtime"] = mtime
            entry["scan_done_windows"] = []
        done = [item for item in (entry.get("scan_done_windows") or []) if isinstance(item, str)]
        if window_key not in done:
            done.append(window_key)
        entry["scan_done_windows"] = done
        self._apply_window_cache(entry, window_cache_updates, valid_window_keys)
        if source_agent:
            entry["source_agent"] = source_agent
        if source_path:
            entry["source_path"] = source_path
        self._save_locked(data)

    def update_source_path(self, session_key: str, source_path: str, *, _state_locked: bool = False) -> None:
        """Update cached transcript source path after relocating a moved session file."""
        if not source_path:
            return
        if not _state_locked:
            with self.lock():
                self.update_source_path(session_key, source_path, _state_locked=True)
            return
        data = self.load()
        sessions = data["conversations"]
        key = self._key(sessions, session_key)
        if key in sessions:
            sessions[key]["source_path"] = source_path
            self._save_locked(data)

    def mark_skipped(self, session_key: str, *, mtime: float, reason: str,
                     source_agent: str = "", source_path: str = "") -> dict[str, Any]:
        with self.lock():
            data = self.load()
            sessions = data["conversations"]
            key = self._key(sessions, session_key)
            entry = sessions.setdefault(key, {})
            entry.update(skip_reason=reason, last_result="skipped",
                         last_extracted_mtime=max(float(entry.get("last_extracted_mtime") or 0), mtime))
            self._clear_scan_failure(entry, mtime)
            if source_agent:
                entry["source_agent"] = source_agent
            if source_path:
                entry["source_path"] = source_path
            self._save_locked(data)
            return dict(entry)

    def can_commit_session(self, session_key: str) -> tuple[bool, float]:
        with self.lock():
            state = self.get_session_state(session_key) or {}
            return not bool(state.get("ignored")), float(state.get("unignored_at") or 0)

    def mark_extracted(self, session_key: str, *, mtime: float, source_agent: str,
                       source_path: str, workspace: str = "", result: str = "written",
                       record_id: str | None = None, source_file: str | None = None,
                       window_cache_updates: dict[str, dict[str, Any]] | None = None,
                       valid_window_keys: set[str] | None = None,
                       _state_locked: bool = False) -> dict[str, Any]:
        if not _state_locked:
            with self.lock():
                return self.mark_extracted(session_key, mtime=mtime, source_agent=source_agent,
                    source_path=source_path, workspace=workspace, result=result,
                    record_id=record_id, source_file=source_file,
                    window_cache_updates=window_cache_updates,
                    valid_window_keys=valid_window_keys,
                    _state_locked=True)
        data = self.load()
        sessions = data["conversations"]
        key = self._key(sessions, session_key)
        entry = sessions.setdefault(key, {})
        if entry.get("ignored"):
            return {"committed": False, "ignored": True}
        entry.update(last_extracted_mtime=max(float(entry.get("last_extracted_mtime") or 0), mtime),
                     last_updated_at=time.time(), last_result=result, source_agent=source_agent,
                     source_path=source_path, workspace=workspace, record_id=record_id,
                     source_file=source_file)
        entry.pop("skip_reason", None)
        self._clear_scan_failure(entry, mtime)
        self._apply_window_cache(entry, window_cache_updates, valid_window_keys)
        self._save_locked(data)
        return {**entry, "committed": True}

    def record_session_recalls(
        self,
        session_key: str,
        files: list[str],
        *,
        expected_unignored_at: float | None = None,
        _state_locked: bool = False,
    ) -> list[str]:
        clean = [item for item in dict.fromkeys(files) if isinstance(item, str) and item]
        if not clean:
            return []
        if not _state_locked:
            with self.lock():
                return self.record_session_recalls(
                    session_key,
                    clean,
                    expected_unignored_at=expected_unignored_at,
                    _state_locked=True,
                )
        data = self.load()
        sessions = data["conversations"]
        entry = sessions.setdefault(self._key(sessions, session_key), {})
        if entry.get("ignored"):
            return []
        if expected_unignored_at is not None and float(entry.get("unignored_at") or 0) != expected_unignored_at:
            return []
        existing = [item for item in (entry.get("recalled_files") or []) if isinstance(item, str) and item]
        seen = set(existing)
        new_files = [item for item in clean if item not in seen]
        if new_files:
            entry["recalled_files"] = existing + new_files
            self._save_locked(data)
        return new_files

    def set_ignored(self, session_key: str, *, ignored: bool, reason: str = "cli",
                    source_agent: str = "", source_path: str = "", workspace: str = "",
                    persist: bool = True, _state_locked: bool = False) -> dict[str, Any]:
        if persist and not _state_locked:
            with self.lock():
                return self.set_ignored(session_key, ignored=ignored, reason=reason,
                    source_agent=source_agent, source_path=source_path, workspace=workspace,
                    persist=True, _state_locked=True)
        data = self.load()
        sessions = data["conversations"]
        entry = sessions.setdefault(self._key(sessions, session_key), {})
        entry["ignored"] = ignored
        if ignored:
            entry.update(ignore_reason=reason, ignored_at=time.time())
            entry.pop("scan_window_mtime", None)
            entry.pop("scan_done_windows", None)
            entry.pop("scan_window_cache", None)
            entry.pop("recalled_files", None)
        else:
            entry["unignored_at"] = time.time()
            entry.pop("ignore_reason", None)
            entry.pop("ignored_at", None)
            entry.pop("scan_window_cache", None)
            entry.pop("recalled_files", None)
            self._clear_scan_failure(entry, float("inf"))
        for key, value in (("source_agent", source_agent), ("source_path", source_path), ("workspace", workspace)):
            if value:
                entry[key] = value
        if persist:
            self._save_locked(data)
        return dict(entry)

    def list_sessions(self, *, ignored_only: bool = False) -> list[dict[str, Any]]:
        return [{**value, "session_key": key} for key, value in sorted(self.load()["conversations"].items())
                if not ignored_only or value.get("ignored")]

    def record_instruction_sync(self, results: list[dict[str, Any]]) -> None:
        failures = [dict(item) for item in results if item.get("status") not in ("updated", "unchanged")]
        with self.lock():
            data = self.load()
            data["instruction_sync_pending"] = bool(failures)
            data["instruction_sync_failures"] = failures
            self._save_locked(data)

    def get_last_runs(self) -> dict[str, list[dict[str, Any]]]:
        path = self.sync_dir / "last_runs.json"
        base: dict[str, list[dict[str, Any]]] = {"scan": [], "consolidate": []}
        if not path.is_file():
            return base
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return base
        if not isinstance(raw, dict):
            return base
        for key, items in raw.items():
            if isinstance(key, str) and isinstance(items, list):
                base[key] = [dict(x) for x in items if isinstance(x, dict)]
        return base

    def record_run_summary(self, kind: str, summary: dict[str, Any], *, max_entries: int = 10) -> None:
        clean_kind = str(kind or "").strip()
        if not clean_kind:
            raise ValueError("run summary kind must be non-empty")
        cap = max(1, int(max_entries))
        item = dict(summary or {})
        if not str(item.get("timestamp") or "").strip():
            item["timestamp"] = datetime.now(timezone.utc).isoformat()
        path = self.sync_dir / "last_runs.json"
        with self.lock("last_runs"):
            current = self.get_last_runs()
            bucket = list(current.get(clean_kind) or [])
            current[clean_kind] = [item, *bucket][:cap]
            _atomic_text(path, json.dumps(current, ensure_ascii=False, indent=2) + "\n")

    def prune_stale_sessions(self, *, missing_max_age_days: int = 30, dry_run: bool = False) -> dict[str, Any]:
        cutoff_age = max(0, int(missing_max_age_days)) * 86400.0
        now_ts = time.time()
        lock_ctx = contextlib.nullcontext() if dry_run else self.lock()
        with lock_ctx:
            data = self.load()
            conversations = data.get("conversations", {})
            updated_convs: dict[str, Any] = {}
            removed_keys: list[str] = []
            cleaned_legacy = 0
            trimmed_recalls = 0
            changed = False

            for key, raw_entry in conversations.items():
                if not isinstance(raw_entry, dict):
                    continue
                entry = dict(raw_entry)
                is_ignored = bool(entry.get("ignored", False))

                # Normalize canonical equivalents before removing legacy camelCase keys.
                if not entry.get("source_path") and entry.get("transcriptPath"):
                    entry["source_path"] = str(entry["transcriptPath"]).strip()
                if not entry.get("last_updated_at") and entry.get("lastUpdatedAt") is not None:
                    entry["last_updated_at"] = entry["lastUpdatedAt"]
                if not entry.get("last_result") and entry.get("lastResult"):
                    entry["last_result"] = str(entry["lastResult"])
                if not entry.get("source_file") and entry.get("lastNoteFile"):
                    entry["source_file"] = str(entry["lastNoteFile"])
                if not entry.get("workspace") and isinstance(entry.get("workspacePaths"), list) and entry["workspacePaths"]:
                    entry["workspace"] = str(entry["workspacePaths"][0] or "")
                if is_ignored:
                    if not entry.get("ignore_reason") and (entry.get("ignoredReason") or entry.get("ignoreReason")):
                        entry["ignore_reason"] = str(entry.get("ignoredReason") or entry.get("ignoreReason"))
                    if not entry.get("ignored_at") and entry.get("ignoredAt") is not None:
                        entry["ignored_at"] = entry["ignoredAt"]
                if not entry.get("unignored_at") and entry.get("unignoredAt") is not None:
                    entry["unignored_at"] = entry["unignoredAt"]

                # Preserve +1.0s APFS sub-second truncation guard when stripping lastExtractedAt.
                if "lastExtractedAt" in entry:
                    wm = _safe_float(entry.get("last_extracted_mtime") or entry.get("lastExtractedAt"))
                    legacy_wm = _safe_float(entry.get("lastExtractedAt"), default=-1.0)
                    if wm > 0 and wm == legacy_wm and not entry.get("legacy_integer_mtime"):
                        entry["last_extracted_mtime"] = wm + 1.0

                had_legacy = False
                for lkey in _LEGACY_SESSION_KEYS:
                    if lkey in entry:
                        entry.pop(lkey, None)
                        had_legacy = True
                if had_legacy:
                    cleaned_legacy += 1
                    changed = True

                raw_recalls = entry.get("recalled_files")
                if isinstance(raw_recalls, list):
                    dedup_recalls = [x for x in dict.fromkeys(raw_recalls) if isinstance(x, str) and x]
                    if len(dedup_recalls) > 200:
                        entry["recalled_files"] = dedup_recalls[-200:]
                        trimmed_recalls += 1
                        changed = True
                    elif dedup_recalls != raw_recalls:
                        entry["recalled_files"] = dedup_recalls
                        changed = True

                # Only prune non-ignored, skipped entries whose source transcript has been missing past cutoff.
                if not is_ignored and entry.get("last_result") == "skipped":
                    src = session_source_path(entry)
                    ref_ts = max(
                        _safe_float(entry.get("last_updated_at")),
                        _safe_float(entry.get("last_extracted_mtime")),
                    )
                    if src and not Path(src).exists() and ref_ts > 0 and (now_ts - ref_ts) >= cutoff_age:
                        removed_keys.append(key)
                        changed = True
                        continue

                if entry != raw_entry:
                    changed = True
                updated_convs[key] = entry

            if changed and not dry_run:
                new_data = dict(data)
                new_data["conversations"] = updated_convs
                self._save_locked(new_data)

            return {
                "dry_run": bool(dry_run),
                "changed": bool(changed),
                "removed_stale_skipped": removed_keys,
                "removed_count": len(removed_keys),
                "cleaned_legacy_entries": cleaned_legacy,
                "trimmed_recall_lists": trimmed_recalls,
                "remaining_sessions": len(updated_convs),
            }

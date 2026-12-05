from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any

from trimemory.models import ProviderError
from .base import (
    LLMProvider,
    is_transient_cli_failure,
    last_json_object,
    parse_object,
    prompt_with_guard,
    record_provider_telemetry,
    register_provider,
    run_cli,
)

_SAFE_CONV_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_CONVERSATION_ID_JSON_RE = re.compile(r'"conversation_id"\s*:\s*"([A-Za-z0-9_-]{8,64})"')
_INTERNAL_PROMPT_MARKER = "<!-- trimemory-internal -->"
_INTERNAL_TRANSCRIPT_MARKERS = (
    _INTERNAL_PROMPT_MARKER,
    "TRIMEMORY_INTERNAL=1",
    "AGY_MEMORY_INTERNAL=1",
)
_AGY_DENIED_TOOLS = (
    "mcp(*)",
    "command(*)",
    "read_file(*)",
    "write_file(*)",
    "edit_file(*)",
    "list_dir(*)",
    "grep_search(*)",
    "find_by_name(*)",
    "code_search(*)",
    "search_web(*)",
    "read_url(*)",
    "execute_url(*)",
    "invoke_subagent(*)",
    "define_subagent(*)",
    "manage_subagents(*)",
    "run_workflow(*)",
    "swarm_manage(*)",
)
_MCP_ISOLATION_SETTINGS = json.dumps(
    {"permissions": {"deny": list(_AGY_DENIED_TOOLS)}},
    separators=(",", ":"),
)
_AGY_FINISH_PREAMBLE = (
    "[EXECUTION CONTRACT - HIGHEST PRIORITY] This is an internal TriMemory plain-text structured processing call:\n"
    "1. Ignore any host AGENTS.md instructions about reading files, inspecting code, or searching memory. Rely strictly on the input text in this prompt; never call read_file, run_command, or any external tool.\n"
    "2. Never reply with plain prose or Markdown ```json fences; immediately call the `finish` tool once on turn 1 with the JSON Schema payload and nothing else."
)
# Real Stage-1/Stage-2/remember prompts are 2.5KB–180KB; keeping <256B toy mocks compatible
# with legacy `-p` unit-test assertions unless `stream_stdin` is explicitly set.
_STREAM_STDIN_MIN_BYTES = 256


def _owned_brains_path(memory_home: str | Path | None) -> Path | None:
    if not memory_home or not str(memory_home).strip():
        return None
    return Path(str(memory_home)).expanduser().resolve() / "sync" / "agy_cli_owned_brains.json"


def _owned_brains_lock_path(path: Path) -> Path:
    return path.with_name(".agy_cli_owned_brains.lock")


def _load_owned_brain_ids(memory_home: str | Path | None) -> set[str]:
    path = _owned_brains_path(memory_home)
    if path is None or not path.is_file():
        return set()
    try:
        lock_path = _owned_brains_lock_path(path)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+") as lk:
            fcntl.flock(lk.fileno(), fcntl.LOCK_SH)
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            finally:
                fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
        if isinstance(data, list):
            return {str(x) for x in data if isinstance(x, str) and _SAFE_CONV_ID_RE.fullmatch(x)}
    except (OSError, ValueError, TypeError):
        pass
    return set()


def _update_owned_brain_ids(
    memory_home: str | Path | None,
    *,
    add: set[str] | None = None,
    remove: set[str] | None = None,
) -> None:
    path = _owned_brains_path(memory_home)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = _owned_brains_lock_path(path)
        with lock_path.open("a+") as lk:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            try:
                current: set[str] = set()
                if path.is_file():
                    try:
                        loaded = json.loads(path.read_text(encoding="utf-8"))
                        if isinstance(loaded, list):
                            current = {str(x) for x in loaded if isinstance(x, str) and _SAFE_CONV_ID_RE.fullmatch(x)}
                    except (OSError, ValueError, TypeError):
                        current = set()
                if add:
                    current |= {x for x in add if _SAFE_CONV_ID_RE.fullmatch(x)}
                if remove:
                    current -= remove
                clean = sorted(current)
                fd, tmp_name = tempfile.mkstemp(prefix=".owned-brains.", suffix=".tmp", dir=str(path.parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        json.dump(clean, handle, ensure_ascii=False)
                        handle.write("\n")
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(tmp_name, path)
                finally:
                    if os.path.exists(tmp_name):
                        try:
                            os.unlink(tmp_name)
                        except OSError:
                            pass
            finally:
                fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


def _valid_agy_cli_brain_root(brain_root: Path | None = None) -> Path | None:
    root = Path.home() / ".gemini" / "antigravity-cli" / "brain" if brain_root is None else Path(brain_root)
    if root.is_symlink() or not root.is_dir():
        return None
    abs_parts = root.expanduser().absolute().parts
    if len(abs_parts) < 2 or abs_parts[-2:] != ("antigravity-cli", "brain"):
        return None
    try:
        resolved = root.resolve()
    except OSError:
        return None
    if len(resolved.parts) < 2 or resolved.parts[-2:] != ("antigravity-cli", "brain"):
        return None
    return resolved


def _valid_agy_cli_child_dir(brain_root: Path, child_name: str) -> Path | None:
    cli_root = brain_root.parent
    if cli_root.is_symlink() or not cli_root.is_dir() or cli_root.name != "antigravity-cli":
        return None
    cand = cli_root / child_name
    if cand.is_symlink() or not cand.is_dir():
        return None
    try:
        resolved = cand.resolve()
        if resolved.parent != cli_root.resolve():
            return None
    except OSError:
        return None
    return resolved


def _inspect_agy_cli_conv_db(db_path: Path) -> str:
    """Return 'internal', 'non_internal', or 'empty_or_unreadable' for a conversations/<cid>.db file."""
    if db_path.is_symlink() or not db_path.is_file():
        return "empty_or_unreadable"
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True, timeout=0.5)
        try:
            row = conn.execute("SELECT step_payload FROM steps WHERE idx=0 LIMIT 1").fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return "empty_or_unreadable"
    if not row or not row[0]:
        return "empty_or_unreadable"
    raw = row[0]
    head = (raw[:32768].decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)[:32768])
    if "#nomem" in head and any(marker in head for marker in _INTERNAL_TRANSCRIPT_MARKERS):
        return "internal"
    return "non_internal"


def _extract_conversation_id_with_trust(*texts: str) -> tuple[str, bool]:
    """Return `(conversation_id, from_trusted_json_envelope)`."""
    non_json_lines: list[str] = []
    for text in texts:
        if not text:
            continue
        parsed_whole = False
        stripped_whole = text.strip()
        if stripped_whole.startswith("{"):
            try:
                obj = json.loads(stripped_whole)
                if isinstance(obj, dict):
                    parsed_whole = True
                    cid = obj.get("conversation_id")
                    if not isinstance(cid, str) and isinstance(obj.get("result"), dict):
                        cid = obj["result"].get("conversation_id")
                    if isinstance(cid, str) and _SAFE_CONV_ID_RE.fullmatch(cid):
                        return cid, True
            except ValueError:
                pass
        if parsed_whole:
            continue
        for line in reversed(text.splitlines()):
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("{"):
                try:
                    obj = json.loads(stripped)
                except ValueError:
                    # Only inspect truncated envelope-like lines, never arbitrary payload text.
                    if '"event"' in stripped or '"session"' in stripped:
                        non_json_lines.append(stripped)
                    continue
                if isinstance(obj, dict):
                    cid = obj.get("conversation_id")
                    if not isinstance(cid, str) and isinstance(obj.get("result"), dict):
                        cid = obj["result"].get("conversation_id")
                    if isinstance(cid, str) and _SAFE_CONV_ID_RE.fullmatch(cid):
                        return cid, True
                    continue
            elif '"conversation_id"' in stripped:
                non_json_lines.append(stripped)
    for line in non_json_lines:
        matches = _CONVERSATION_ID_JSON_RE.findall(line)
        if matches:
            return matches[-1], False
    return "", False


def _extract_conversation_id(*texts: str) -> str:
    cid, _ = _extract_conversation_id_with_trust(*texts)
    return cid


def _has_non_internal_user_transcript(entry: Path) -> bool:
    """Return True if a readable transcript exists inside `entry` and lacks internal markers."""
    candidates = (
        entry / ".system_generated" / "logs" / "transcript.jsonl",
        entry / "transcript.jsonl",
    )
    for cand in candidates:
        if cand.is_symlink() or not cand.is_file():
            continue
        try:
            with cand.open("r", encoding="utf-8", errors="replace") as handle:
                head = handle.read(16384)
        except OSError:
            return True
        if not ("#nomem" in head and any(marker in head for marker in _INTERNAL_TRANSCRIPT_MARKERS)):
            return True
    return False


def _remove_conv_sidecars(brain_root: Path, conversation_id: str) -> bool:
    ok = True
    conv_dir = _valid_agy_cli_child_dir(brain_root, "conversations")
    if conv_dir is not None:
        for suffix in (".db", ".db-wal", ".db-shm", ".pb"):
            fp = conv_dir / f"{conversation_id}{suffix}"
            if fp.is_symlink():
                ok = False
                continue
            if fp.is_file():
                try:
                    fp.unlink()
                except OSError:
                    ok = False
    pres_dir = _valid_agy_cli_child_dir(brain_root, "presence")
    if pres_dir is not None:
        lock_fp = pres_dir / f"{conversation_id}.lock"
        if not lock_fp.is_symlink() and lock_fp.is_file():
            try:
                lock_fp.unlink()
            except OSError:
                ok = False
    return ok


def _cleanup_agy_cli_brain_dir(
    conversation_id: str,
    brain_root: Path | None = None,
    *,
    require_internal: bool = True,
    trusted_envelope: bool = False,
) -> bool:
    if not _SAFE_CONV_ID_RE.fullmatch(conversation_id):
        return False
    root = _valid_agy_cli_brain_root(brain_root)
    if root is None:
        return False
    target = root / conversation_id
    if target.is_symlink():
        return False
    target_exists = target.is_dir()
    if target_exists:
        try:
            if target.resolve().parent != root:
                return False
        except OSError:
            return False

    conv_dir = _valid_agy_cli_child_dir(root, "conversations")
    conv_db = (conv_dir / f"{conversation_id}.db") if conv_dir is not None else None
    db_state = _inspect_agy_cli_conv_db(conv_db) if conv_db is not None and conv_db.exists() else "missing"
    if db_state == "non_internal":
        return False

    if require_internal:
        if trusted_envelope:
            # Trusted envelope from our own subprocess: allow empty/early-aborted dirs,
            # but still refuse any directory/db whose transcript belongs to a non-internal user session.
            if target_exists and _has_non_internal_user_transcript(target):
                return False
        else:
            brain_internal = target_exists and _is_internal_agy_cli_brain_dir(target)
            if not brain_internal and db_state != "internal":
                return False

    ok = True
    if target_exists:
        try:
            shutil.rmtree(target)
        except OSError:
            ok = False
    if not _remove_conv_sidecars(root, conversation_id):
        ok = False
    return ok


def _latest_tree_mtime(directory: Path) -> float:
    latest = directory.stat().st_mtime
    for dirpath, _dirnames, filenames in os.walk(str(directory), followlinks=False):
        try:
            d_mtime = os.stat(dirpath, follow_symlinks=False).st_mtime
            if d_mtime > latest:
                latest = d_mtime
        except OSError:
            pass
        for fname in filenames:
            fpath = os.path.join(dirpath, fname)
            try:
                f_mtime = os.stat(fpath, follow_symlinks=False).st_mtime
                if f_mtime > latest:
                    latest = f_mtime
            except OSError:
                pass
    return latest


def _latest_conv_files_mtime(conv_dir: Path, cid: str) -> float:
    latest = 0.0
    for suffix in (".db", ".db-wal", ".db-shm", ".pb"):
        fp = conv_dir / f"{cid}{suffix}"
        try:
            st = os.stat(str(fp), follow_symlinks=False)
            if st.st_mtime > latest:
                latest = st.st_mtime
        except OSError:
            continue
    return latest


def _is_internal_agy_cli_brain_dir(entry: Path, owned_ids: set[str] | None = None) -> bool:
    if owned_ids and entry.name in owned_ids:
        return True
    candidates = (
        entry / ".system_generated" / "logs" / "transcript.jsonl",
        entry / "transcript.jsonl",
    )
    for cand in candidates:
        if cand.is_symlink() or not cand.is_file():
            continue
        try:
            with cand.open("r", encoding="utf-8", errors="replace") as handle:
                head = handle.read(16384)
        except OSError:
            continue
        if "#nomem" in head and any(marker in head for marker in _INTERNAL_TRANSCRIPT_MARKERS):
            return True
    return False


def cleanup_stale_agy_cli_brains(
    brain_root: Path | None = None,
    max_age_sec: int = 3600,
    *,
    owned_ids: set[str] | None = None,
    memory_home: str | Path | None = None,
    only_internal: bool = True,
) -> int:
    """Safely delete stale TriMemory internal session directories and conversations/*.db sidecars."""
    root = _valid_agy_cli_brain_root(brain_root)
    if root is None:
        return 0
    tracked_owned = set(owned_ids or ())
    if memory_home is not None:
        tracked_owned |= _load_owned_brain_ids(memory_home)
    now = time.time()
    removed_ids: set[str] = set()
    kept_brain_ids: set[str] = set()
    try:
        entries = list(root.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        cid = entry.name
        if not _SAFE_CONV_ID_RE.fullmatch(cid):
            continue
        try:
            if entry.resolve().parent != root:
                continue
            if only_internal and not _is_internal_agy_cli_brain_dir(entry, tracked_owned):
                kept_brain_ids.add(cid)
                continue
            mtime = _latest_tree_mtime(entry)
            conv_dir_chk = _valid_agy_cli_child_dir(root, "conversations")
            if conv_dir_chk is not None:
                mtime = max(mtime, _latest_conv_files_mtime(conv_dir_chk, cid))
            if max_age_sec > 0 and (now - mtime) < max_age_sec:
                kept_brain_ids.add(cid)
                continue
            shutil.rmtree(entry)
            _remove_conv_sidecars(root, cid)
            removed_ids.add(cid)
        except OSError:
            kept_brain_ids.add(cid)
            continue

    conv_dir = _valid_agy_cli_child_dir(root, "conversations")
    if conv_dir is not None:
        try:
            conv_entries = list(conv_dir.iterdir())
        except OSError:
            conv_entries = []
        for db_entry in conv_entries:
            if db_entry.is_symlink() or not db_entry.is_file() or db_entry.suffix != ".db":
                continue
            cid = db_entry.stem
            if not _SAFE_CONV_ID_RE.fullmatch(cid) or cid in removed_ids or cid in kept_brain_ids:
                continue
            mtime = _latest_conv_files_mtime(conv_dir, cid)
            if max_age_sec > 0 and mtime > 0 and (now - mtime) < max_age_sec:
                continue
            db_state = _inspect_agy_cli_conv_db(db_entry)
            if db_state == "non_internal":
                continue
            if only_internal and db_state != "internal" and cid not in tracked_owned:
                continue
            if _remove_conv_sidecars(root, cid):
                removed_ids.add(cid)

    if removed_ids and memory_home is not None:
        _update_owned_brain_ids(memory_home, remove=removed_ids)
    return len(removed_ids)


def _unwrap_agy_envelope(raw_stdout: str) -> dict[str, Any]:
    raw_envelope = last_json_object(raw_stdout)
    if raw_envelope.get("event") == "result" and isinstance(raw_envelope.get("result"), dict):
        return raw_envelope["result"]
    return raw_envelope


def _extract_envelope_telemetry(raw_stdout: str) -> dict[str, Any]:
    if not raw_stdout:
        return {}
    try:
        env = _unwrap_agy_envelope(raw_stdout)
    except ProviderError:
        return {}
    meta: dict[str, Any] = {}
    dur = env.get("duration_seconds")
    if isinstance(dur, (int, float)) and not isinstance(dur, bool):
        meta["duration_seconds"] = float(dur)
    turns = env.get("num_turns")
    if isinstance(turns, int) and not isinstance(turns, bool):
        meta["num_turns"] = turns
    fin = env.get("finished_reason")
    if isinstance(fin, str) and fin.strip():
        meta["finished_reason"] = fin.strip()
    usage = env.get("usage")
    if isinstance(usage, dict):
        meta["usage"] = usage
    return meta


@register_provider("agy-cli")
class AGYCLIProvider(LLMProvider):
    def _should_use_stream_stdin(self, prompt: str) -> bool:
        explicit = getattr(self, "stream_stdin", None)
        if explicit is None:
            explicit = getattr(self.cfg, "stream_stdin", None)
        if explicit is not None:
            return bool(explicit)
        return len(prompt.encode("utf-8")) >= _STREAM_STDIN_MIN_BYTES

    def generate_structured(self, *, system_prompt: str, user_prompt: str, json_schema: dict[str, Any], schema_name: str, timeout_sec: int | None = None) -> dict[str, Any]:
        timeout = self.cfg.timeout_sec if timeout_sec is None else timeout_sec
        binary = self.cfg.cli_bin or os.environ.get("AGY_BIN") or shutil.which("agy") or str(Path.home() / ".local/bin/agy")
        caller_prompt = prompt_with_guard(_INTERNAL_PROMPT_MARKER + "\n" + system_prompt, user_prompt)
        use_stream = self._should_use_stream_stdin(caller_prompt)
        effective_system = (
            _INTERNAL_PROMPT_MARKER
            + "\n"
            + _AGY_FINISH_PREAMBLE
            + ("\n\n" + system_prompt if system_prompt else "")
        )
        prompt = prompt_with_guard(effective_system, user_prompt)
        raw_stdout = ""
        raw_stderr = ""
        started = time.monotonic()
        tel_status = "ok"
        tel_retryable: bool | None = None
        tel_error = ""
        tel_meta: dict[str, Any] = {}
        try:
            with tempfile.TemporaryDirectory(prefix="trimemory-agy-") as cwd:
                schema_path = Path(cwd) / "schema.json"
                schema_path.write_text(json.dumps(json_schema, ensure_ascii=False), encoding="utf-8")
                command = [
                    binary,
                    "--disable-slash-commands",
                    "--sandbox",
                    "--model",
                    self.cfg.model,
                ]
                if use_stream:
                    command.extend(["--input-format", "stream-json", "--output-format", "stream-json"])
                else:
                    command.extend(["--output-format", "json"])
                command.extend([
                    "--json-schema",
                    str(schema_path),
                    "--print-timeout",
                    f"{timeout}s",
                    "--settings",
                    _MCP_ISOLATION_SETTINGS,
                ])
                effort = (self.cfg.reasoning_effort or "").strip()
                if effort:
                    command.extend(["--effort", effort])
                if use_stream:
                    stdin_payload: str | None = (
                        json.dumps(
                            {"event": "user", "message": {"role": "user", "content": prompt}},
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                else:
                    command.extend(["-p", prompt])
                    stdin_payload = None
                result = run_cli(
                    command,
                    prompt=None,
                    input_text=stdin_payload,
                    timeout=timeout + 15,
                    cwd=cwd,
                    extra_env={"AGY_MEMORY_INTERNAL": "1"},
                )
            raw_stdout = result.stdout or ""
            raw_stderr = result.stderr or ""
            try:
                envelope = _unwrap_agy_envelope(raw_stdout)
                tel_meta = _extract_envelope_telemetry(raw_stdout)
                if envelope.get("finished_reason") == "print_timeout":
                    raise ProviderError("AGY CLI print timeout", retryable=True)
                if (
                    str(envelope.get("status") or "").upper() == "ERROR"
                    and envelope.get("structured_output") is None
                    and not envelope.get("response")
                ):
                    err_msg = str(envelope.get("error") or "AGY CLI returned error status")
                    raise ProviderError(
                        err_msg,
                        retryable=is_transient_cli_failure(0, raw_stdout + "\n" + err_msg, raw_stderr),
                    )
                output = envelope.get("structured_output")
                return parse_object(output if output is not None else envelope.get("response"), json_schema)
            except ProviderError as exc:
                if not exc.retryable and is_transient_cli_failure(0, raw_stdout, raw_stderr):
                    raise ProviderError(str(exc), retryable=True) from exc
                raise
        except ProviderError as exc:
            tel_status = "error"
            tel_retryable = bool(exc.retryable)
            tel_error = str(exc)
            if not raw_stdout:
                raw_stdout = str(getattr(exc, "_cli_stdout", "") or "")
            if not raw_stderr:
                raw_stderr = str(getattr(exc, "_cli_stderr", "") or "")
            if not tel_meta and raw_stdout:
                tel_meta = _extract_envelope_telemetry(raw_stdout)
            raise
        finally:
            elapsed_ms = int(max(0.0, (time.monotonic() - started) * 1000.0))
            record_provider_telemetry(
                self.cfg,
                provider_type="agy-cli",
                model=self.cfg.model,
                schema_name=schema_name,
                prompt_chars=len(prompt),
                elapsed_ms=elapsed_ms,
                status=tel_status,
                retryable=tel_retryable,
                duration_seconds=tel_meta.get("duration_seconds"),
                num_turns=tel_meta.get("num_turns"),
                finished_reason=tel_meta.get("finished_reason"),
                usage=tel_meta.get("usage"),
                stream_stdin=use_stream,
                error_text=tel_error,
                memory_home=getattr(self, "memory_home", None),
            )
            conv_id, from_envelope = _extract_conversation_id_with_trust(raw_stdout, raw_stderr)
            if conv_id:
                cleaned = _cleanup_agy_cli_brain_dir(conv_id, trusted_envelope=from_envelope)
                mem_home = getattr(self, "memory_home", None)
                if not cleaned and from_envelope and mem_home is not None:
                    _update_owned_brain_ids(mem_home, add={conv_id})

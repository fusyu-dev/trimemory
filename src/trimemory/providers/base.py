from __future__ import annotations

import fcntl
import http.client
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib import error, request

from trimemory.config import ProviderConfig
from trimemory.models import ProviderError

_RETRYABLE_HTTP_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_TRANSIENT_CLI_CODE_RE = re.compile(r"(?<![\d.])(?:503|429)(?![\d.])")
_CLI_METRIC_NOISE_RE = re.compile(
    r'"(?:[a-z_]*tokens?|duration_seconds|elapsed_ms|latency_ms|prompt_chars|num_turns)"\s*:\s*[\d.]+',
    re.IGNORECASE,
)
_ORIG_URLOPEN = request.urlopen
_ORIG_SUBPROCESS_RUN = subprocess.run


class _NoRedirectHandler(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise error.HTTPError(req.full_url, code, f"Redirect refused: {msg}", headers, fp)


_NO_REDIRECT_OPENER = request.build_opener(_NoRedirectHandler())
_TRANSIENT_CLI_PHRASES = (
    "no capacity available",
    "resource_exhausted",
    "rate limit",
    "print timeout",
    "timed out",
)
_TRANSIENT_API_CODES = frozenset({
    "rate_limit_exceeded",
    "rate_limit",
    "server_error",
    "internal_error",
    "overloaded",
    "overloaded_error",
    "service_unavailable",
    "resource_exhausted",
    "timeout",
    "timed_out",
    "stream_truncated",
})
_TELEMETRY_MAX_BYTES = 1_048_576


class LLMProvider(ABC):
    def __init__(self, cfg: ProviderConfig, *, memory_home: str | Path | None = None):
        self.cfg = cfg
        self.memory_home = memory_home

    @abstractmethod
    def generate_structured(self, *, system_prompt: str, user_prompt: str, json_schema: dict[str, Any], schema_name: str, timeout_sec: int | None = None) -> dict[str, Any]:
        raise NotImplementedError


_PROVIDERS: dict[str, type[LLMProvider]] = {}


def register_provider(name: str, provider: type[LLMProvider] | None = None):
    def register(cls: type[LLMProvider]) -> type[LLMProvider]:
        _PROVIDERS[name] = cls
        return cls
    return register(provider) if provider is not None else register


def create_provider(cfg: ProviderConfig, *, memory_home: str | Path | None = None) -> LLMProvider:
    try:
        cls = _PROVIDERS[cfg.type]
    except KeyError as exc:
        raise ValueError("Unknown LLM provider: " + cfg.type) from exc
    provider = cls(cfg)
    if memory_home is not None:
        provider.memory_home = memory_home
    return provider


def _matches_json_type(val: Any, expected: Any) -> bool:
    if isinstance(expected, list):
        return any(_matches_json_type(val, item) for item in expected if isinstance(item, str))
    if not isinstance(expected, str):
        return True
    if expected == "object":
        return isinstance(val, dict)
    if expected == "array":
        return isinstance(val, list)
    if expected == "string":
        return isinstance(val, str)
    if expected == "boolean":
        return isinstance(val, bool)
    if expected == "integer":
        return isinstance(val, int) and not isinstance(val, bool)
    if expected == "number":
        return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))
    if expected == "null":
        return val is None
    return True


def _matches_enum(val: Any, enum_values: list[Any]) -> bool:
    for candidate in enum_values:
        if isinstance(val, bool) or isinstance(candidate, bool):
            if type(val) is type(candidate) and val == candidate:
                return True
        elif isinstance(val, (int, float)) and isinstance(candidate, (int, float)):
            if val == candidate:
                return True
        elif type(val) is type(candidate) and val == candidate:
            return True
    return False


def parse_object(value: Any, schema: dict[str, Any], *, allow_fences: bool = False) -> dict[str, Any]:
    if isinstance(value, str):
        text = value.strip()
        if allow_fences and text.startswith("```"):
            lines = text.splitlines()
            if len(lines) >= 2 and lines[-1].strip() == "```":
                text = "\n".join(lines[1:-1]).strip()
        try:
            value = json.loads(text)
        except (ValueError, TypeError) as exc:
            raise ProviderError("Provider returned invalid JSON") from exc
    if not isinstance(value, dict):
        raise ProviderError("Provider output must be a JSON object")

    def check_node(node: Any, node_schema: dict[str, Any], path: str) -> None:
        expected_type = node_schema.get("type")
        if expected_type is not None and not _matches_json_type(node, expected_type):
            raise ProviderError(
                f"Provider output has invalid type at {path}: expected {expected_type}, got {type(node).__name__}"
            )
        enum_vals = node_schema.get("enum")
        if isinstance(enum_vals, list) and not _matches_enum(node, enum_vals):
            raise ProviderError(f"Provider output has invalid enum value at {path}: {node!r}")
        if isinstance(node, dict):
            missing = [key for key in node_schema.get("required", []) if key not in node]
            if missing:
                raise ProviderError("Provider output is missing required fields at " + path + ": " + ", ".join(missing))
            properties = node_schema.get("properties", {})
            for key, child in node.items():
                if isinstance(properties.get(key), dict):
                    check_node(child, properties[key], path + "." + key)
        elif isinstance(node, list) and isinstance(node_schema.get("items"), dict):
            for index, child in enumerate(node):
                check_node(child, node_schema["items"], path + "[" + str(index) + "]")

    check_node(value, schema, "$")
    return value


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        secs = float(text)
    except ValueError:
        secs = None
    if secs is not None:
        if math.isfinite(secs):
            return max(1.0, min(3600.0, secs))
        return None
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(1.0, min(3600.0, dt.timestamp() - time.time()))


def _decode_stream(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def is_transient_cli_failure(returncode: int, stdout: str = "", stderr: str = "") -> bool:
    if returncode == 3:
        return True
    cleaned_stdout = _CLI_METRIC_NOISE_RE.sub(" ", stdout or "")
    combined = f"{cleaned_stdout}\n{stderr or ''}".lower()
    if _TRANSIENT_CLI_CODE_RE.search(combined):
        return True
    return any(phrase in combined for phrase in _TRANSIENT_CLI_PHRASES)


def is_transient_api_error(code: str = "", message: str = "", status: object = None) -> bool:
    if isinstance(status, int) and status in _RETRYABLE_HTTP_STATUS:
        return True
    if isinstance(status, str) and status.isdigit() and int(status) in _RETRYABLE_HTTP_STATUS:
        return True
    low_code = (code or "").strip().lower()
    if low_code in _TRANSIENT_API_CODES:
        return True
    if any(tok in low_code for tok in ("rate_limit", "server_error", "overloaded", "unavailable", "timeout", "exhausted")):
        return True
    combined = f"{low_code}\n{(message or '').lower()}"
    if re.search(r"(?<!\d)(?:408|429|500|502|503|504)(?!\d)", combined):
        return True
    return any(
        phrase in combined
        for phrase in (
            "no capacity available",
            "resource_exhausted",
            "rate limit",
            "overloaded",
            "high traffic",
            "server error",
            "service unavailable",
            "timed out",
            "timeout",
            "stream truncated",
        )
    )


def record_provider_telemetry(
    cfg: ProviderConfig | None,
    *,
    provider_type: str,
    model: str,
    schema_name: str = "",
    prompt_chars: int = 0,
    elapsed_ms: int = 0,
    status: str = "ok",
    retryable: bool | None = None,
    duration_seconds: float | None = None,
    num_turns: int | None = None,
    finished_reason: str | None = None,
    usage: dict[str, Any] | None = None,
    stream_stdin: bool | None = None,
    error_text: str = "",
    memory_home: str | Path | None = None,
) -> None:
    """Best-effort JSONL telemetry strictly inside explicit/env TRIMEMORY_HOME."""
    try:
        explicit_home = (
            memory_home
            or (getattr(cfg, "memory_home", None) if cfg is not None else None)
            or os.environ.get("TRIMEMORY_HOME", "").strip()
        )
        if not explicit_home or not str(explicit_home).strip():
            return
        home_path = Path(str(explicit_home).strip()).expanduser().resolve()
        log_dir = home_path / "sync" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "provider_telemetry.jsonl"
        lock_path = log_dir / ".provider_telemetry.lock"
        entry: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "provider": provider_type,
            "model": model,
            "schema_name": schema_name,
            "prompt_chars": int(prompt_chars),
            "elapsed_ms": int(elapsed_ms),
            "status": status,
        }
        if stream_stdin is not None:
            entry["stream_stdin"] = bool(stream_stdin)
        if retryable is not None:
            entry["retryable"] = bool(retryable)
        if duration_seconds is not None:
            entry["duration_seconds"] = float(duration_seconds)
        if num_turns is not None:
            entry["num_turns"] = int(num_turns)
        if finished_reason:
            entry["finished_reason"] = str(finished_reason)
        if isinstance(usage, dict):
            entry["usage"] = usage
        if error_text:
            from trimemory.adapters import sanitize_secrets
            entry["error"] = sanitize_secrets(str(error_text))[:240]
        with lock_path.open("a+") as lk_handle:
            fcntl.flock(lk_handle.fileno(), fcntl.LOCK_EX)
            try:
                if log_path.is_file() and log_path.stat().st_size > _TELEMETRY_MAX_BYTES:
                    backup = log_path.with_name(log_path.name + ".1")
                    fd, tmp_name = tempfile.mkstemp(prefix=".telemetry.", suffix=".tmp", dir=str(log_dir))
                    try:
                        os.close(fd)
                        shutil.copyfile(str(log_path), tmp_name)
                        os.replace(tmp_name, backup)
                        with log_path.open("r+b") as handle:
                            handle.truncate(0)
                    finally:
                        if os.path.exists(tmp_name):
                            try:
                                os.unlink(tmp_name)
                            except OSError:
                                pass
                with log_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            finally:
                fcntl.flock(lk_handle.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass


def _percentile_int(sorted_vals: list[int], pct: float) -> int:
    if not sorted_vals:
        return 0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = int(math.ceil(pct * len(sorted_vals))) - 1
    idx = max(0, min(len(sorted_vals) - 1, idx))
    return sorted_vals[idx]


def _extract_token_counts(usage: Any) -> tuple[int, int]:
    if not isinstance(usage, dict):
        return 0, 0
    in_tok = 0
    out_tok = 0
    for key in ("input_tokens", "prompt_tokens", "inputTokens", "promptTokens"):
        val = usage.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            in_tok = val
            break
    for key in ("output_tokens", "completion_tokens", "outputTokens", "completionTokens"):
        val = usage.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            out_tok = val
            break
    return in_tok, out_tok


def summarize_provider_telemetry(
    memory_home: str | Path | None,
    *,
    max_entries: int = 200,
) -> dict[str, Any]:
    """Read and aggregate recent provider telemetry JSONL entries (read-only)."""
    empty: dict[str, Any] = {
        "total_calls": 0,
        "ok_calls": 0,
        "error_calls": 0,
        "error_rate": 0.0,
        "avg_ms": 0,
        "p50_ms": 0,
        "p95_ms": 0,
        "total_prompt_chars": 0,
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "by_schema": {},
        "recent": [],
    }
    if not memory_home:
        return empty
    log_path = Path(str(memory_home)).expanduser().resolve() / "sync" / "logs" / "provider_telemetry.jsonl"
    raw_lines: list[str] = []
    for candidate in (Path(str(log_path) + ".1"), log_path):
        if not candidate.is_file():
            continue
        try:
            raw_lines.extend(candidate.read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            continue
    if not raw_lines:
        return empty
    entries: list[dict[str, Any]] = []
    for line in raw_lines[-max(1, int(max_entries)) * 2 :]:
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    entries = entries[-max(1, int(max_entries)) :]
    if not entries:
        return empty

    ok_calls = 0
    err_calls = 0
    latencies: list[int] = []
    total_prompt_chars = 0
    total_in_tok = 0
    total_out_tok = 0
    by_schema_raw: dict[str, dict[str, Any]] = {}

    for item in entries:
        st = str(item.get("status") or "ok")
        is_ok = st == "ok"
        if is_ok:
            ok_calls += 1
        else:
            err_calls += 1
        ms = int(item.get("elapsed_ms") or 0)
        if ms >= 0:
            latencies.append(ms)
        total_prompt_chars += int(item.get("prompt_chars") or 0)
        in_t, out_t = _extract_token_counts(item.get("usage"))
        total_in_tok += in_t
        total_out_tok += out_t

        sname = str(item.get("schema_name") or "unknown")
        bucket = by_schema_raw.setdefault(
            sname,
            {"calls": 0, "ok": 0, "errors": 0, "latencies": [], "input_tokens": 0, "output_tokens": 0},
        )
        bucket["calls"] += 1
        if is_ok:
            bucket["ok"] += 1
        else:
            bucket["errors"] += 1
        if ms >= 0:
            bucket["latencies"].append(ms)
        bucket["input_tokens"] += in_t
        bucket["output_tokens"] += out_t

    total_calls = len(entries)
    sorted_lat = sorted(latencies)
    by_schema: dict[str, dict[str, Any]] = {}
    for sname, b in sorted(by_schema_raw.items()):
        slat = sorted(b["latencies"])
        by_schema[sname] = {
            "calls": b["calls"],
            "ok": b["ok"],
            "errors": b["errors"],
            "avg_ms": int(round(sum(slat) / len(slat))) if slat else 0,
            "p95_ms": _percentile_int(slat, 0.95),
            "input_tokens": b["input_tokens"],
            "output_tokens": b["output_tokens"],
        }

    recent = []
    for item in reversed(entries[-10:]):
        rec = {
            "timestamp": item.get("timestamp", ""),
            "provider": item.get("provider", ""),
            "model": item.get("model", ""),
            "schema_name": item.get("schema_name", ""),
            "elapsed_ms": int(item.get("elapsed_ms") or 0),
            "prompt_chars": int(item.get("prompt_chars") or 0),
            "status": item.get("status", "ok"),
        }
        if item.get("error"):
            rec["error"] = str(item["error"])[:160]
        if isinstance(item.get("usage"), dict):
            rec["usage"] = item["usage"]
        recent.append(rec)

    return {
        "total_calls": total_calls,
        "ok_calls": ok_calls,
        "error_calls": err_calls,
        "error_rate": round(err_calls / total_calls, 4) if total_calls else 0.0,
        "avg_ms": int(round(sum(sorted_lat) / len(sorted_lat))) if sorted_lat else 0,
        "p50_ms": _percentile_int(sorted_lat, 0.50),
        "p95_ms": _percentile_int(sorted_lat, 0.95),
        "total_prompt_chars": total_prompt_chars,
        "total_input_tokens": total_in_tok,
        "total_output_tokens": total_out_tok,
        "by_schema": by_schema,
        "recent": recent,
    }


def post_json(cfg: ProviderConfig, endpoint: str, payload: dict[str, Any], timeout: int) -> tuple[str, str]:
    if not cfg.base_url:
        raise ProviderError("Provider base_url is required")
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    headers.update(cfg.extra_headers)
    key = cfg.resolve_api_key()
    if key:
        headers["Authorization"] = "Bearer " + key
    req = request.Request(cfg.base_url.rstrip("/") + endpoint, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
    try:
        open_fn = request.urlopen if request.urlopen is not _ORIG_URLOPEN else _NO_REDIRECT_OPENER.open
        with open_fn(req, timeout=timeout) as response:
            return response.read().decode("utf-8"), response.headers.get("Content-Type", "")
    except error.HTTPError as exc:
        raw_retry = (exc.headers.get("Retry-After") or exc.headers.get("retry-after")) if exc.headers else None
        exc.close()
        retryable = exc.code in _RETRYABLE_HTTP_STATUS
        retry_after = _parse_retry_after(raw_retry) if retryable else None
        raise ProviderError(
            "Provider HTTP error: " + str(exc.code),
            retryable=retryable,
            retry_after_sec=retry_after,
        ) from exc
    except (error.URLError, http.client.HTTPException, OSError, UnicodeError, TimeoutError) as exc:
        retryable = isinstance(
            exc, (error.URLError, http.client.HTTPException, TimeoutError, socket.timeout, ConnectionError)
        )
        raise ProviderError("Provider request failed: " + str(exc), retryable=retryable) from exc


def run_cli(
    command: list[str],
    *,
    prompt: str | None = None,
    input_text: str | None = None,
    timeout: int,
    cwd: str,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["TRIMEMORY_INTERNAL"] = "1"
    if extra_env:
        env.update(extra_env)
    stdin_payload = input_text if input_text is not None else prompt
    try:
        if subprocess.run is not _ORIG_SUBPROCESS_RUN:
            result = subprocess.run(command, input=stdin_payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", timeout=timeout, cwd=cwd, env=env, check=False)
        else:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=cwd,
                env=env,
                start_new_session=True,
            )
            try:
                out, err_s = proc.communicate(input=stdin_payload, timeout=timeout)
            except BaseException as exc:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                out_t: str | bytes | None = None
                err_t: str | bytes | None = None
                try:
                    out_t, err_t = proc.communicate(timeout=0.3)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                    try:
                        out_t, err_t = proc.communicate(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        for stream in (proc.stdin, proc.stdout, proc.stderr):
                            if stream is not None:
                                try:
                                    stream.close()
                                except OSError:
                                    pass
                        try:
                            proc.wait(timeout=1.0)
                        except subprocess.TimeoutExpired:
                            pass
                if isinstance(exc, subprocess.TimeoutExpired):
                    exc.stdout = out_t if out_t else exc.stdout
                    exc.stderr = err_t if err_t else exc.stderr
                raise
            result = subprocess.CompletedProcess(command, proc.returncode, out, err_s)
    except subprocess.TimeoutExpired as exc:
        err = ProviderError("Provider CLI timed out", retryable=True)
        err._cli_stdout = _decode_stream(getattr(exc, "stdout", None))
        err._cli_stderr = _decode_stream(getattr(exc, "stderr", None))
        raise err from exc
    except OSError as exc:
        raise ProviderError("Could not start provider CLI: " + str(exc), retryable=False) from exc
    if result.returncode:
        from trimemory.adapters import sanitize_secrets
        raw_stdout = _decode_stream(result.stdout)
        raw_stderr = _decode_stream(result.stderr)
        detail = ""
        for stream in (raw_stderr, raw_stdout):
            stripped = stream.strip()
            if stripped:
                detail = sanitize_secrets(stripped.splitlines()[0])[:240]
                break
        suffix = f": {detail}" if detail else ""
        err = ProviderError(
            "Provider CLI exited with status " + str(result.returncode) + suffix,
            retryable=is_transient_cli_failure(result.returncode, raw_stdout, raw_stderr),
        )
        err._cli_stdout = raw_stdout
        err._cli_stderr = raw_stderr
        raise err
    return result


def last_json_object(stdout: str) -> dict[str, Any]:
    for line in reversed(stdout.splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    # Some CLIs emit one pretty-printed JSON document instead of JSONL.
    try:
        value = json.loads(stdout)
    except ValueError as exc:
        raise ProviderError("Provider CLI returned invalid JSON") from exc
    if not isinstance(value, dict):
        raise ProviderError("Provider CLI output must be a JSON object")
    return value


def prompt_with_guard(system_prompt: str, user_prompt: str) -> str:
    return "#nomem\n" + system_prompt + "\n\n" + user_prompt

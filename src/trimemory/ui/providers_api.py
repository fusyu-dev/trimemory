from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any
from urllib import error as url_error, request as url_request
from urllib.parse import urlsplit

from ..config import DEFAULT_OPENAI_BASE_URL, ProviderConfig


_VALID_PROVIDER_TYPES = ("agy-cli", "codex-cli", "claude-cli", "openai-responses", "openai-chat")
_HTTP_PROVIDER_TYPES = frozenset({"openai-responses", "openai-chat"})
_CLI_PROVIDER_BIN_MAP = {
    "agy-cli": "agy",
    "codex-cli": "codex",
    "claude-cli": "claude",
}
_VALID_REASONING_EFFORTS = frozenset({"", "minimal", "low", "medium", "high", "xhigh"})


def _mask_secret(secret: str) -> str:
    raw = str(secret or "")
    if not raw:
        return ""
    if len(raw) < 8:
        return "••••"
    return f"{raw[:3]}…{raw[-4:]}"


def _resolve_cli_binary(provider_type: str, custom_bin: str = "") -> tuple[str, bool]:
    explicit = str(custom_bin or "").strip()
    if explicit:
        expanded = Path(explicit).expanduser()
        if expanded.is_file() and os.access(str(expanded), os.X_OK):
            return str(expanded), True
        found = shutil.which(explicit)
        if found and os.access(found, os.X_OK):
            return found, True
        return explicit, False

    bin_name = _CLI_PROVIDER_BIN_MAP.get(provider_type, "")
    if not bin_name:
        return "", False
    candidates: list[str] = []
    if provider_type == "agy-cli":
        env_bin = os.environ.get("AGY_BIN", "").strip()
        if env_bin:
            candidates.append(env_bin)
    which_bin = shutil.which(bin_name)
    if which_bin:
        candidates.append(which_bin)
    home_dir = Path.home()
    candidates.extend([
        str(home_dir / ".local" / "bin" / bin_name),
        f"/opt/homebrew/bin/{bin_name}",
        f"/usr/local/bin/{bin_name}",
    ])
    for cand in candidates:
        p = Path(cand).expanduser()
        if p.is_file() and os.access(str(p), os.X_OK):
            return str(p), True
    return bin_name, False


def _detect_local_cli_bins() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for ptype, bname in _CLI_PROVIDER_BIN_MAP.items():
        path_str, found = _resolve_cli_binary(ptype)
        out[ptype] = {"bin_name": bname, "found": found, "path": path_str if found else ""}
    return out


def _serialize_provider(p: ProviderConfig) -> dict[str, Any]:
    env_name = str(p.api_key_env or "").strip()
    env_set = bool(env_name and os.environ.get(env_name, "").strip())
    return {
        "type": str(p.type or "openai-responses"),
        "model": str(p.model or ""),
        "base_url": str(p.base_url or ""),
        "api_key_env": env_name,
        "api_key_env_set": env_set,
        "has_api_key": bool(p.api_key),
        "api_key_masked": _mask_secret(p.api_key),
        "cli_bin": str(p.cli_bin or ""),
        "reasoning_effort": str(p.reasoning_effort or ""),
        "strict_schema": bool(p.strict_schema),
        "timeout_sec": int(p.timeout_sec or 300),
        "extra_headers": dict(p.extra_headers or {}),
    }


def _serialize_presets(presets: dict[str, dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for key, val in (presets or {}).items():
        if not isinstance(val, dict):
            continue
        cleaned = dict(val)
        if cleaned.get("api_key"):
            cleaned["has_api_key"] = True
            cleaned["api_key_masked"] = _mask_secret(str(cleaned["api_key"]))
            cleaned["api_key"] = ""
        out[str(key)] = cleaned
    return out


def _parse_provider_update(raw: Any, existing: ProviderConfig, label: str) -> ProviderConfig:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object")
    ptype = str(raw.get("type") or "").strip()
    if ptype not in _VALID_PROVIDER_TYPES:
        raise ValueError(f"{label}.type must be one of: {', '.join(_VALID_PROVIDER_TYPES)}")
    model = str(raw.get("model") or "").strip()
    if not model or len(model) > 200 or any(c in model for c in ("\r", "\n", "\x00")):
        raise ValueError(f"{label}.model is required and must be a single line (<= 200 chars)")

    raw_timeout = raw.get("timeout_sec", existing.timeout_sec or (1800 if ptype == "agy-cli" else 300))
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)) or int(raw_timeout) != raw_timeout:
        raise ValueError(f"{label}.timeout_sec must be an integer between 10 and 7200")
    timeout_sec = int(raw_timeout)
    if timeout_sec < 10 or timeout_sec > 7200:
        raise ValueError(f"{label}.timeout_sec is out of range (10..7200)")

    effort = str(raw.get("reasoning_effort") or "").strip().lower()
    if effort == "none":
        effort = ""
    if effort not in _VALID_REASONING_EFFORTS:
        raise ValueError(f"{label}.reasoning_effort must be one of: '', minimal, low, medium, high, xhigh")

    cli_bin = str(raw.get("cli_bin") or "").strip()
    if any(c in cli_bin for c in ("\r", "\n", "\x00")):
        raise ValueError(f"{label}.cli_bin contains invalid characters")

    base_url = str(raw.get("base_url") or "").strip()
    api_key_env = str(raw.get("api_key_env") or "").strip()
    if api_key_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", api_key_env):
        raise ValueError(f"{label}.api_key_env must be a valid environment variable name")

    strict_schema = bool(raw.get("strict_schema", True))
    raw_headers = raw.get("extra_headers")
    extra_headers: dict[str, str] = {}
    if raw_headers is not None:
        if not isinstance(raw_headers, dict):
            raise ValueError(f"{label}.extra_headers must be a JSON object")
        for hk, hv in raw_headers.items():
            k_str = str(hk).strip()
            v_str = str(hv).strip()
            if not k_str or any(c in k_str or c in v_str for c in ("\r", "\n", "\x00")):
                raise ValueError(f"{label}.extra_headers contains invalid header key or value")
            extra_headers[k_str] = v_str

    clear_key = bool(raw.get("clear_api_key", False))
    incoming_key = str(raw.get("api_key") or "").strip()
    if any(c in incoming_key for c in ("\r", "\n", "\x00")):
        raise ValueError(f"{label}.api_key contains invalid characters")
    if clear_key:
        final_key = ""
    elif incoming_key:
        final_key = incoming_key
    else:
        final_key = str(existing.api_key or "")

    if ptype in _HTTP_PROVIDER_TYPES:
        if not base_url:
            base_url = DEFAULT_OPENAI_BASE_URL
        parsed_url = urlsplit(base_url)
        if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
            raise ValueError(f"{label}.base_url must be a valid http:// or https:// URL")
    else:
        # Keep non-HTTP CLI configs clean
        base_url = ""
        api_key_env = ""
        final_key = ""
        extra_headers = {}

    return ProviderConfig(
        type=ptype,
        model=model,
        base_url=base_url,
        api_key=final_key,
        api_key_env=api_key_env,
        cli_bin=cli_bin if ptype not in _HTTP_PROVIDER_TYPES else "",
        reasoning_effort=effort if ptype in ("agy-cli", "openai-responses") else "",
        strict_schema=strict_schema,
        timeout_sec=timeout_sec,
        extra_headers=extra_headers,
    )


def _probe_provider_config(p: ProviderConfig) -> dict[str, Any]:
    """Read-only zero-token connectivity / executable probe for a ProviderConfig."""
    started = time.monotonic()
    if p.type in _CLI_PROVIDER_BIN_MAP:
        resolved, ok = _resolve_cli_binary(p.type, p.cli_bin)
        if not ok:
            return {
                "ok": False,
                "kind": "cli",
                "type": p.type,
                "binary": resolved,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "detail": f"CLI executable not found or not executable: {resolved}",
            }
        version_line = ""
        try:
            env = os.environ.copy()
            env["TRIMEMORY_INTERNAL"] = "1"
            proc = subprocess.run(
                [resolved, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3.0,
                env=env,
                check=False,
            )
            for stream in (proc.stdout, proc.stderr):
                first = next((ln.strip() for ln in (stream or "").splitlines() if ln.strip()), "")
                if first:
                    version_line = first[:120]
                    break
        except (OSError, subprocess.TimeoutExpired):
            version_line = ""
        return {
            "ok": True,
            "kind": "cli",
            "type": p.type,
            "binary": resolved,
            "version": version_line,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "detail": f"Executable ready: {resolved}" + (f" ({version_line})" if version_line else ""),
        }

    # HTTP API probe: GET <base_url>/models (no redirects, zero LLM token cost; bypass proxy on loopback)
    from ..providers.base import _NO_REDIRECT_OPENER, _NoRedirectHandler

    endpoint = p.base_url.rstrip("/") + "/models"
    key = p.resolve_api_key()
    headers = {"Accept": "application/json"}
    headers.update(p.extra_headers)
    if key:
        headers["Authorization"] = "Bearer " + key
    req = url_request.Request(endpoint, headers=headers, method="GET")
    host_name = (urlsplit(endpoint).hostname or "").lower()
    opener = (
        url_request.build_opener(url_request.ProxyHandler({}), _NoRedirectHandler())
        if host_name in ("127.0.0.1", "localhost", "::1")
        else _NO_REDIRECT_OPENER
    )
    try:
        with opener.open(req, timeout=5.0) as resp:
            status_code = int(getattr(resp, "status", 200))
            body_text = resp.read(262144).decode("utf-8", errors="replace")
        elapsed_ms = int((time.monotonic() - started) * 1000)
        model_count: int | None = None
        model_listed: bool | None = None
        try:
            parsed = json.loads(body_text)
            if isinstance(parsed, dict) and isinstance(parsed.get("data"), list):
                ids = [str(m.get("id") or "") for m in parsed["data"] if isinstance(m, dict)]
                model_count = len(ids)
                model_listed = p.model in ids if ids else None
        except ValueError:
            pass
        return {
            "ok": True,
            "kind": "http",
            "type": p.type,
            "endpoint": endpoint,
            "http_status": status_code,
            "has_key": bool(key),
            "model_count": model_count,
            "model_listed": model_listed,
            "elapsed_ms": elapsed_ms,
            "detail": (
                f"HTTP {status_code} ({elapsed_ms}ms)"
                + (f" · {model_count} models" if model_count is not None else "")
                + (" · model matched" if model_listed is True else (" · model not in /models list" if model_listed is False else ""))
            ),
        }
    except url_error.HTTPError as exc:
        code = int(exc.code)
        exc.close()
        elapsed_ms = int((time.monotonic() - started) * 1000)
        # 404/405 on /models means the server is reachable even if /models isn't exposed.
        reachable_no_models = code in (404, 405)
        return {
            "ok": reachable_no_models,
            "kind": "http",
            "type": p.type,
            "endpoint": endpoint,
            "http_status": code,
            "has_key": bool(key),
            "elapsed_ms": elapsed_ms,
            "detail": (
                f"Endpoint reachable (HTTP {code} on /models; API may still work for POST)"
                if reachable_no_models
                else f"HTTP {code} error (check API key / base URL)"
            ),
        }
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "kind": "http",
            "type": p.type,
            "endpoint": endpoint,
            "has_key": bool(key),
            "elapsed_ms": elapsed_ms,
            "detail": f"Connection failed: {exc}",
        }

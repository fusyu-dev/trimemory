from __future__ import annotations

import json
import shutil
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


@register_provider("claude-cli")
class ClaudeCLIProvider(LLMProvider):
    def generate_structured(self, *, system_prompt: str, user_prompt: str, json_schema: dict[str, Any], schema_name: str, timeout_sec: int | None = None) -> dict[str, Any]:
        binary = self.cfg.cli_bin or shutil.which("claude") or "claude"
        command = [binary, "-p", "--output-format", "json", "--json-schema", json.dumps(json_schema, ensure_ascii=False), "--model", self.cfg.model]
        timeout = self.cfg.timeout_sec if timeout_sec is None else timeout_sec
        prompt = prompt_with_guard(system_prompt, user_prompt)
        started = time.monotonic()
        tel_status = "ok"
        tel_retryable: bool | None = None
        tel_error = ""
        tel_usage: dict[str, Any] | None = None
        try:
            with tempfile.TemporaryDirectory(prefix="trimemory-claude-") as cwd:
                result = run_cli(command, prompt=prompt, timeout=timeout, cwd=cwd)
            raw_stdout = result.stdout or ""
            raw_stderr = result.stderr or ""
            try:
                envelope = last_json_object(raw_stdout)
                if isinstance(envelope.get("usage"), dict):
                    tel_usage = envelope["usage"]
                structured = envelope.get("structured_output")
                if structured is None:
                    structured = envelope.get("result")
                if structured is None:
                    structured = envelope
                return parse_object(structured, json_schema)
            except ProviderError as exc:
                if not exc.retryable and is_transient_cli_failure(0, raw_stdout, raw_stderr):
                    raise ProviderError(str(exc), retryable=True) from exc
                raise
        except ProviderError as exc:
            tel_status = "error"
            tel_retryable = bool(exc.retryable)
            tel_error = str(exc)
            raise
        finally:
            elapsed_ms = int(max(0.0, (time.monotonic() - started) * 1000.0))
            record_provider_telemetry(
                self.cfg,
                provider_type="claude-cli",
                model=self.cfg.model,
                schema_name=schema_name,
                prompt_chars=len(prompt),
                elapsed_ms=elapsed_ms,
                status=tel_status,
                retryable=tel_retryable,
                usage=tel_usage,
                error_text=tel_error,
                memory_home=getattr(self, "memory_home", None),
            )


@register_provider("codex-cli")
class CodexCLIProvider(LLMProvider):
    def generate_structured(self, *, system_prompt: str, user_prompt: str, json_schema: dict[str, Any], schema_name: str, timeout_sec: int | None = None) -> dict[str, Any]:
        binary = self.cfg.cli_bin or shutil.which("codex") or "codex"
        timeout = self.cfg.timeout_sec if timeout_sec is None else timeout_sec
        prompt = prompt_with_guard(system_prompt, user_prompt)
        started = time.monotonic()
        tel_status = "ok"
        tel_retryable: bool | None = None
        tel_error = ""
        try:
            with tempfile.TemporaryDirectory(prefix="trimemory-codex-") as cwd:
                schema_path = Path(cwd) / "schema.json"
                output_path = Path(cwd) / "output.json"
                schema_path.write_text(json.dumps(json_schema, ensure_ascii=False), encoding="utf-8")
                command = [binary, "exec", "--skip-git-repo-check", "--output-schema", str(schema_path), "-o", str(output_path), "-m", self.cfg.model, "-"]
                result = run_cli(command, prompt=prompt, timeout=timeout, cwd=cwd)
                raw_stdout = result.stdout or ""
                raw_stderr = result.stderr or ""
                try:
                    output = output_path.read_text(encoding="utf-8")
                except (OSError, UnicodeError) as exc:
                    raise ProviderError(
                        "Codex CLI did not write a readable output file",
                        retryable=is_transient_cli_failure(0, raw_stdout, raw_stderr),
                    ) from exc
            try:
                return parse_object(output, json_schema)
            except ProviderError as exc:
                if not exc.retryable and is_transient_cli_failure(0, raw_stdout, raw_stderr):
                    raise ProviderError(str(exc), retryable=True) from exc
                raise
        except ProviderError as exc:
            tel_status = "error"
            tel_retryable = bool(exc.retryable)
            tel_error = str(exc)
            raise
        finally:
            elapsed_ms = int(max(0.0, (time.monotonic() - started) * 1000.0))
            record_provider_telemetry(
                self.cfg,
                provider_type="codex-cli",
                model=self.cfg.model,
                schema_name=schema_name,
                prompt_chars=len(prompt),
                elapsed_ms=elapsed_ms,
                status=tel_status,
                retryable=tel_retryable,
                error_text=tel_error,
                memory_home=getattr(self, "memory_home", None),
            )

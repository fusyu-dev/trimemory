from __future__ import annotations

import json
import time
from typing import Any

from trimemory.models import ProviderError
from .base import (
    LLMProvider,
    is_transient_api_error,
    parse_object,
    post_json,
    record_provider_telemetry,
    register_provider,
)


@register_provider("openai-chat")
class OpenAIChatProvider(LLMProvider):
    def generate_structured(self, *, system_prompt: str, user_prompt: str, json_schema: dict[str, Any], schema_name: str, timeout_sec: int | None = None) -> dict[str, Any]:
        if self.cfg.strict_schema:
            response_format = {"type": "json_schema", "json_schema": {"name": schema_name, "strict": True, "schema": json_schema}}
        else:
            response_format = {"type": "json_object"}
            system_prompt += "\nReturn a strict JSON object matching this JSON Schema:\n" + json.dumps(json_schema, ensure_ascii=False)
        payload = {"model": self.cfg.model, "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}], "response_format": response_format}
        timeout = self.cfg.timeout_sec if timeout_sec is None else timeout_sec
        started = time.monotonic()
        tel_status = "ok"
        tel_retryable: bool | None = None
        tel_error = ""
        tel_usage: dict[str, Any] | None = None
        try:
            body, _ = post_json(self.cfg, "/chat/completions", payload, timeout)
            try:
                envelope = json.loads(body)
            except (ValueError, TypeError) as exc:
                raise ProviderError("Chat API returned invalid JSON") from exc
            if not isinstance(envelope, dict):
                raise ProviderError("Chat API returned a non-object envelope")
            if isinstance(envelope.get("error"), dict) and envelope["error"]:
                err_obj = envelope["error"]
                code = str(err_obj.get("code") or err_obj.get("type") or "").strip()
                msg = str(err_obj.get("message") or "").strip()
                status = err_obj.get("status")
                raise ProviderError(
                    "Chat API error: " + (msg or code or "failed"),
                    retryable=is_transient_api_error(code=code, message=msg, status=status),
                )
            if isinstance(envelope.get("usage"), dict):
                tel_usage = envelope["usage"]
            try:
                message = envelope["choices"][0]["message"]
                if not isinstance(message, dict):
                    raise TypeError("message is not a dict")
            except (TypeError, KeyError, IndexError) as exc:
                raise ProviderError("Chat API returned an invalid response") from exc
            refusal = message.get("refusal")
            content = message.get("content")
            if (content is None or (isinstance(content, str) and not content.strip())) and isinstance(refusal, str) and refusal.strip():
                raise ProviderError("Model refused structured output: " + refusal.strip(), retryable=False)
            if content is None:
                raise ProviderError("Chat API returned an empty message content")
            return parse_object(content, json_schema, allow_fences=not self.cfg.strict_schema)
        except ProviderError as exc:
            tel_status = "error"
            tel_retryable = bool(exc.retryable)
            tel_error = str(exc)
            raise
        finally:
            elapsed_ms = int(max(0.0, (time.monotonic() - started) * 1000.0))
            record_provider_telemetry(
                self.cfg,
                provider_type="openai-chat",
                model=self.cfg.model,
                schema_name=schema_name,
                prompt_chars=len(system_prompt) + len(user_prompt),
                elapsed_ms=elapsed_ms,
                status=tel_status,
                retryable=tel_retryable,
                usage=tel_usage,
                error_text=tel_error,
                memory_home=getattr(self, "memory_home", None),
            )

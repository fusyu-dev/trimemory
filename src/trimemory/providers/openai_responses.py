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


def _extract_error_details(payload: dict[str, Any]) -> tuple[str, str, object]:
    err = payload.get("error")
    if not isinstance(err, dict) and isinstance(payload.get("response"), dict):
        err = payload["response"].get("error")
    if isinstance(err, dict):
        code = str(err.get("code") or err.get("type") or "").strip()
        msg = str(err.get("message") or "").strip()
        status = err.get("status") or err.get("http_status") or payload.get("status_code")
        return code, msg, status
    code = str(payload.get("code") or "").strip()
    msg = str(payload.get("message") or "").strip()
    return code, msg, payload.get("status_code")


def _extract_response(body: str, content_type: str) -> dict[str, Any]:
    if "text/event-stream" in content_type.lower() or body.lstrip().startswith(("data:", "event:")):
        response = None
        failed_payload: dict[str, Any] | None = None
        incomplete_payload: dict[str, Any] | None = None
        error_payload: dict[str, Any] | None = None
        saw_progress = False
        for event in body.replace("\r\n", "\n").split("\n\n"):
            event_name = ""
            data_lines: list[str] = []
            for line in event.splitlines():
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            data = "\n".join(data_lines)
            if not data or data == "[DONE]":
                continue
            try:
                payload = json.loads(data)
            except ValueError:
                continue
            if not isinstance(payload, dict):
                continue
            ptype = str(payload.get("type") or event_name or "")
            if ptype == "response.completed" and isinstance(payload.get("response"), dict):
                response = payload["response"]
            elif ptype == "response.failed":
                failed_payload = payload
            elif ptype == "response.incomplete":
                incomplete_payload = payload
            elif ptype == "error" or isinstance(payload.get("error"), dict):
                error_payload = payload
            elif ptype.startswith("response."):
                saw_progress = True
        if isinstance(response, dict):
            return response
        if failed_payload is not None or error_payload is not None:
            src = failed_payload if failed_payload is not None else (error_payload or {})
            code, msg, status = _extract_error_details(src)
            detail = msg or code or "stream failed"
            raise ProviderError(
                "Responses stream error: " + detail,
                retryable=is_transient_api_error(code=code, message=msg, status=status),
            )
        if incomplete_payload is not None:
            resp_obj = incomplete_payload.get("response")
            inc_details = resp_obj.get("incomplete_details") if isinstance(resp_obj, dict) else None
            reason = str((inc_details or {}).get("reason") or "stream_truncated").strip()
            retryable = reason.lower() not in ("content_filter", "safety")
            raise ProviderError(f"Responses stream incomplete ({reason})", retryable=retryable)
        raise ProviderError("Responses stream did not complete", retryable=saw_progress)
    try:
        response = json.loads(body)
    except ValueError as exc:
        raise ProviderError("Responses API returned invalid JSON") from exc
    if not isinstance(response, dict):
        raise ProviderError("Responses API returned a non-object envelope")
    if isinstance(response.get("error"), dict) and response["error"]:
        code, msg, status = _extract_error_details(response)
        raise ProviderError(
            "Responses API error: " + (msg or code or "failed"),
            retryable=is_transient_api_error(code=code, message=msg, status=status),
        )
    if response.get("status") == "incomplete":
        inc_details = response.get("incomplete_details") if isinstance(response.get("incomplete_details"), dict) else {}
        reason = str((inc_details or {}).get("reason") or "incomplete").strip()
        retryable = reason.lower() not in ("content_filter", "safety")
        raise ProviderError(f"Responses API incomplete ({reason})", retryable=retryable)
    return response


@register_provider("openai-responses")
class OpenAIResponsesProvider(LLMProvider):
    def generate_structured(self, *, system_prompt: str, user_prompt: str, json_schema: dict[str, Any], schema_name: str, timeout_sec: int | None = None) -> dict[str, Any]:
        payload = {"model": self.cfg.model, "instructions": system_prompt, "input": [{"role": "user", "content": [{"type": "input_text", "text": user_prompt}]}], "text": {"format": {"type": "json_schema", "name": schema_name, "strict": self.cfg.strict_schema, "schema": json_schema}}}
        if self.cfg.reasoning_effort:
            payload["reasoning"] = {"effort": self.cfg.reasoning_effort}
        timeout = self.cfg.timeout_sec if timeout_sec is None else timeout_sec
        started = time.monotonic()
        tel_status = "ok"
        tel_retryable: bool | None = None
        tel_error = ""
        tel_usage: dict[str, Any] | None = None
        try:
            body, content_type = post_json(self.cfg, "/responses", payload, timeout)
            envelope = _extract_response(body, content_type)
            if isinstance(envelope.get("usage"), dict):
                tel_usage = envelope["usage"]
            output = envelope.get("output_text")
            refusals: list[str] = []
            if isinstance(envelope.get("refusal"), str) and envelope["refusal"].strip():
                refusals.append(envelope["refusal"].strip())
            items = envelope.get("output")
            if not isinstance(items, list):
                items = []
            parts: list[str] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                chunks = item.get("content")
                if not isinstance(chunks, list):
                    continue
                for chunk in chunks:
                    if not isinstance(chunk, dict):
                        continue
                    ctype = chunk.get("type")
                    if ctype == "output_text" and isinstance(chunk.get("text"), str):
                        parts.append(chunk["text"])
                    elif ctype == "refusal":
                        ref_msg = str(chunk.get("refusal") or chunk.get("text") or "safety refusal").strip()
                        if ref_msg:
                            refusals.append(ref_msg)
            if not isinstance(output, str) or not output.strip():
                output = "".join(parts)
            if not output.strip() and refusals:
                raise ProviderError("Model refused structured output: " + "; ".join(refusals), retryable=False)
            return parse_object(output, json_schema)
        except ProviderError as exc:
            tel_status = "error"
            tel_retryable = bool(exc.retryable)
            tel_error = str(exc)
            raise
        finally:
            elapsed_ms = int(max(0.0, (time.monotonic() - started) * 1000.0))
            record_provider_telemetry(
                self.cfg,
                provider_type="openai-responses",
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

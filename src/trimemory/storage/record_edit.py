from __future__ import annotations

from dataclasses import replace
import json
import time
from typing import Any
from uuid import uuid4

from ..models import MemoryRecord, VALID_APPLICABILITIES, VALID_CATEGORIES


def require_managed_record(category: str) -> None:
    if category == "task_group":
        raise ValueError("task_group content is maintained by Stage-2 and is read-only")


def edit_record(data: dict[str, Any], record: MemoryRecord | None = None) -> MemoryRecord:
    title = str(data.get("title", record.title if record else "")).strip()
    if not title:
        raise ValueError("title is required")
    category = str(data.get("category", record.category if record else "note"))
    if category not in VALID_CATEGORIES:
        raise ValueError("invalid category")
    require_managed_record(category)
    if record:
        require_managed_record(record.category)
    default_app = (record.applicability or "unknown") if record else "universal"
    applicability = str(data.get("applicability", default_app)).strip() or default_app
    if applicability not in VALID_APPLICABILITIES:
        raise ValueError("invalid applicability")
    has_body = "raw_memory" in data or "body" in data
    body = str(data.get("raw_memory", data.get("body", ""))) if has_body else (record.summary if record else "")
    workspace = str(data.get("workspace", record.workspace if record else ""))
    tags = data.get("tags", record.tags if record else [])
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise ValueError("tags must be a list of strings")
    raw_memory = record.raw_memory if record and not has_body else body
    if record:
        try:
            extraction = json.loads(record.raw_memory)
        except (TypeError, ValueError):
            extraction = None
        if isinstance(extraction, dict) and "rollout_summary" in extraction:
            extraction["applicability"] = applicability
            extraction["workspace"] = workspace
            if "workspace" in data:
                extraction["scope"] = "project" if workspace.strip() else "global"
            if has_body:
                extraction["rollout_summary"] = body
                if extraction.get("scope", "global") == "project":
                    extraction["extracted_tips"] = []
                    extraction["extracted_preferences"] = []
                elif category in ("preference", "tip"):
                    target_field = "extracted_preferences" if category == "preference" else "extracted_tips"
                    other_field = "extracted_tips" if category == "preference" else "extracted_preferences"
                    extraction[target_field] = [body.strip()] if body.strip() else []
                    extraction[other_field] = []
            raw_memory = json.dumps(extraction, ensure_ascii=False)
        elif isinstance(extraction, dict) and "promoted_from" in extraction:
            # Preserve promoted runbook provenance metadata while storing edited Markdown in `summary`.
            raw_memory = record.raw_memory
    values = dict(
        title=title,
        category=category,
        applicability=applicability,
        raw_memory=raw_memory,
        summary=body,
        workspace=workspace,
        tags=tags,
    )
    if record:
        values["updated_at"] = int(time.time())
        values["consolidated_at"] = None
        return replace(record, **values)
    key = "note-" + uuid4().hex[:12]
    return MemoryRecord(id=key, slug=key, source_agent="manual", **values)

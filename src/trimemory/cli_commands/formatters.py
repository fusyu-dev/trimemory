from __future__ import annotations

from datetime import datetime, timezone
import inspect
import json
from pathlib import Path
import re
import shutil
from typing import Any


def _iso_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _open_engine(home: Path, *, read_only: bool = False) -> Any:
    from ..storage import StorageEngine

    if read_only and _accepts_kwarg(StorageEngine, "read_only"):
        return StorageEngine(memory_home=home, read_only=True)
    return StorageEngine(memory_home=home)


def _rotate_log_file(path: Path, max_bytes: int = 1_048_576) -> bool:
    try:
        from ..storage import state as state_mod

        fn = getattr(state_mod, "rotate_log_file", None)
        if callable(fn):
            return bool(fn(path, max_bytes=max_bytes))
    except Exception:
        pass
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size <= max_bytes:
            return False
        rotated = path.with_name(path.name + ".1")
        shutil.copyfile(path, rotated)
        with path.open("r+b") as handle:
            handle.truncate(0)
        return True
    except OSError:
        return False


def _record_prose(record: Any) -> str:
    summary = str(getattr(record, "summary", "") or "")
    raw_mem = str(getattr(record, "raw_memory", "") or "")
    if raw_mem and not raw_mem.lstrip().startswith("{"):
        return raw_mem if len(raw_mem) >= len(summary) else summary
    return summary


def _parse_markdown_headings(text: str) -> list[dict[str, Any]]:
    lines = text.splitlines()
    raw_headings: list[dict[str, Any]] = []
    in_fence = False
    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = re.match(r"^(#{1,6})\s+(.+?)\s*$", stripped)
        if match:
            raw_headings.append({
                "level": len(match.group(1)),
                "title": match.group(2).strip(),
                "start_line": idx,
                "end_line": len(lines),
            })
    for i, cur in enumerate(raw_headings):
        for nxt in raw_headings[i + 1:]:
            if nxt["level"] <= cur["level"]:
                cur["end_line"] = max(cur["start_line"], nxt["start_line"] - 1)
                break
    return raw_headings


def _search_hit_card(record: Any, query: str) -> dict[str, Any]:
    prose = _record_prose(record)
    body_chars = getattr(record, "body_chars", None)
    if body_chars is None:
        body_chars = len(prose)
    body_lines = getattr(record, "body_lines", None)
    if body_lines is None:
        body_lines = len(prose.splitlines()) if prose else 0
    match_line = getattr(record, "match_line", None)
    match_heading = getattr(record, "match_heading", None)

    if (match_line is None or match_heading is None) and prose:
        tokens = [tok for tok in re.findall(r"\S+", query or "") if tok]
        folded = prose.casefold()
        hit_idx = -1
        for tok in tokens:
            pos = folded.find(tok.casefold())
            if pos >= 0:
                hit_idx = pos
                break
        if hit_idx >= 0:
            computed_line = prose.count("\n", 0, hit_idx) + 1
            if match_line is None:
                match_line = computed_line
            if match_heading is None:
                headings = _parse_markdown_headings(prose)
                for h in reversed(headings):
                    if h["start_line"] <= (match_line or computed_line):
                        match_heading = f"{'#' * h['level']} {h['title']}"
                        break

    score_val = getattr(record, "score", None)
    return {
        "id": record.id,
        "slug": record.slug,
        "category": record.category,
        "title": record.title,
        "source_file": record.source_file,
        "transcript_path": record.transcript_path,
        "workspace": record.workspace,
        "applicability": record.applicability,
        "recall_count": record.recall_count,
        "updated_at": record.updated_at,
        "score": round(float(score_val), 4) if score_val is not None else None,
        "body_chars": int(body_chars),
        "body_lines": int(body_lines),
        "match_line": int(match_line) if match_line is not None else None,
        "match_heading": match_heading,
        "matched_snippet": record.matched_snippet,
    }


def _dedupe_record_dict(rec_dict: dict[str, Any], *, raw: bool) -> dict[str, Any]:
    out = dict(rec_dict)
    if raw:
        return out
    raw_mem = str(out.get("raw_memory") or "")
    if raw_mem.lstrip().startswith("{"):
        try:
            parsed = json.loads(raw_mem)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and "rollout_summary" in parsed:
            summary_str = str(out.get("summary") or "").strip()
            rollout_str = str(parsed.get("rollout_summary") or "").strip()
            if summary_str and rollout_str == summary_str:
                compact_meta = {k: v for k, v in parsed.items() if k != "rollout_summary"}
                out["raw_memory"] = json.dumps(compact_meta, ensure_ascii=False)
                out["raw_memory_compacted"] = True
    return out


def _parse_line_spec(spec: str, total_lines: int) -> tuple[int, int]:
    cleaned = spec.strip()
    match = re.fullmatch(r"(\d+)(?:\s*[:\-]\s*(\d+))?", cleaned)
    if not match:
        raise ValueError(f"invalid --lines range: {spec!r} (expected START:END)")
    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) is not None else start
    if start < 1 or end < start:
        raise ValueError(f"invalid --lines range: {spec!r} (1-based START <= END required)")
    if total_lines <= 0:
        return (1, 0)
    clamped_start = min(start, total_lines)
    clamped_end = min(end, total_lines)
    return (clamped_start, clamped_end)


def _format_record_view_bridge(
    engine: Any,
    record: Any,
    *,
    raw: bool = False,
    outline: bool = False,
    section: str | None = None,
    lines: str | None = None,
    around: str | None = None,
    context_lines: int = 5,
) -> dict[str, Any]:
    engine_fn = getattr(engine, "format_record_view", None)
    if callable(engine_fn):
        view = engine_fn(
            record,
            raw=raw,
            outline=outline,
            section=section,
            lines=lines,
            around=around,
            context_lines=context_lines,
        )
        if isinstance(view, dict):
            has_wrapper = "record" in view and isinstance(view["record"], dict)
            norm_view = dict(view["record"]) if has_wrapper else dict(view)
            is_sliced_req = bool(
                outline
                or (section and section.strip())
                or (lines and lines.strip())
                or (around and around.strip())
            )
            if section and section.strip():
                matched_sec = norm_view.get("matched_section", view.get("matched_section"))
                if matched_sec is None:
                    raise ValueError(f"section not found: {section}")
            if is_sliced_req and not raw:
                norm_view.pop("summary", None)
                norm_view.pop("raw_memory", None)
            if "slice" in norm_view and "content" not in norm_view:
                norm_view["content"] = norm_view["slice"]
            if (
                "start_line" in norm_view
                and "end_line" in norm_view
                and "line_range" not in norm_view
            ):
                norm_view["line_range"] = [norm_view["start_line"], norm_view["end_line"]]
            raw_matches = norm_view.get("matches", view.get("matches"))
            if isinstance(raw_matches, list):
                norm_matches = [
                    {
                        **item,
                        "content": item.get("content", item.get("text", "")),
                        "text": item.get("text", item.get("content", "")),
                    }
                    if isinstance(item, dict)
                    else item
                    for item in raw_matches
                ]
                norm_view["matches"] = norm_matches
            merged_top = dict(view) if has_wrapper else {}
            for k in (
                "view_mode",
                "headings",
                "outline",
                "matched_section",
                "section",
                "start_line",
                "end_line",
                "line_range",
                "lines",
                "slice",
                "content",
                "matches",
                "mode",
            ):
                if k in norm_view:
                    merged_top[k] = norm_view[k]
            merged_top["record"] = norm_view
            return merged_top

    prose = _record_prose(record)
    all_lines = prose.splitlines()
    total_lines = len(all_lines)
    headings = _parse_markdown_headings(prose)
    is_sliced = bool(outline or section or lines or around)

    rec_dict = _dedupe_record_dict(record.to_dict(), raw=raw)
    rec_dict["body_chars"] = len(prose)
    rec_dict["body_lines"] = total_lines

    if not is_sliced:
        return {"record": rec_dict}

    # In sliced modes, omit full-document summary/raw_memory unless --raw is explicitly requested.
    if not raw:
        rec_dict.pop("summary", None)
        rec_dict.pop("raw_memory", None)

    payload: dict[str, Any] = {"record": rec_dict}
    if outline:
        rec_dict["headings"] = headings
        payload["headings"] = headings

    if section:
        target = section.strip().lstrip("#").strip().casefold()
        matched = next((h for h in headings if h["title"].casefold() == target), None)
        if matched is None:
            matched = next((h for h in headings if target in h["title"].casefold()), None)
        if matched is None:
            raise ValueError(f"section not found: {section}")
        s_line, e_line = matched["start_line"], matched["end_line"]
        sec_text = "\n".join(all_lines[s_line - 1:e_line])
        rec_dict["matched_section"] = matched
        rec_dict["line_range"] = [s_line, e_line]
        rec_dict["content"] = sec_text
        payload["matched_section"] = matched
        payload["line_range"] = [s_line, e_line]
        payload["content"] = sec_text

    if lines:
        s_line, e_line = _parse_line_spec(lines, total_lines)
        slice_text = "\n".join(all_lines[s_line - 1:e_line]) if e_line >= s_line and total_lines > 0 else ""
        rec_dict["line_range"] = [s_line, e_line]
        rec_dict["content"] = slice_text
        payload["line_range"] = [s_line, e_line]
        payload["content"] = slice_text

    if around:
        ctx = max(0, int(context_lines))
        terms = [t.casefold() for t in re.findall(r"\S+", around) if t]
        hit_lines = [
            idx
            for idx, ln in enumerate(all_lines, start=1)
            if terms and any(t in ln.casefold() for t in terms)
        ]
        windows: list[list[int]] = []
        for ln_no in hit_lines:
            w_start = max(1, ln_no - ctx)
            w_end = min(total_lines, ln_no + ctx)
            if windows and w_start <= windows[-1][1] + 1:
                windows[-1][1] = max(windows[-1][1], w_end)
            else:
                windows.append([w_start, w_end])
        matches = [
            {
                "start_line": w[0],
                "end_line": w[1],
                "content": "\n".join(all_lines[w[0] - 1:w[1]]),
            }
            for w in windows
        ]
        rec_dict["matches"] = matches
        payload["matches"] = matches

    return payload


def _compute_sync_budgets(engine: Any, home: Path, cfg: Any) -> list[dict[str, Any]]:
    from ..sync_targets import DEFAULT_MAX_TARGET_FILE_BYTES, infer_target_view, sync_instruction_targets

    if not cfg.instruction_targets:
        return []
    raw_items = sync_instruction_targets(
        l0_summary=engine.read_l0_summary(),
        l0_by_view=engine.read_l0_views(),
        targets=list(cfg.instruction_targets),
        memory_home=home,
        dry_run=True,
        target_views=cfg.target_views,
    )
    budgets: list[dict[str, Any]] = []
    for item in raw_items:
        max_bytes = int(item.get("max_bytes") or DEFAULT_MAX_TARGET_FILE_BYTES)
        expanded = int(item.get("expanded_bytes") or item.get("bytes") or 0)
        ratio = item.get("usage_ratio")
        if ratio is None:
            ratio = round(expanded / max_bytes, 4) if max_bytes > 0 else 0.0
        budgets.append({
            "target": item.get("target", ""),
            "view": infer_target_view(str(item.get("target") or ""), cfg.target_views),
            "bytes": int(item.get("bytes") or 0),
            "expanded_bytes": expanded,
            "max_bytes": max_bytes,
            "usage_ratio": float(ratio),
            "compacted": bool(item.get("compacted", False)),
            "status": item.get("status", "unknown"),
            **({"error": item["error"]} if item.get("error") else {}),
        })
    return budgets


def _read_last_runs(state: Any, home: Path) -> dict[str, list[dict[str, Any]]]:
    getter = getattr(state, "get_last_runs", None)
    if callable(getter):
        data = getter()
        if isinstance(data, dict):
            return {
                "scan": list(data.get("scan") or []),
                "consolidate": list(data.get("consolidate") or []),
            }
    runs_path = home / "sync" / "last_runs.json"
    if runs_path.is_file():
        try:
            raw = json.loads(runs_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {
                    "scan": list(raw.get("scan") or []),
                    "consolidate": list(raw.get("consolidate") or []),
                }
        except Exception:
            pass
    return {"scan": [], "consolidate": []}


def _session_key(state: Any, session: str, agent: str) -> str:
    sessions = state.list_sessions()

    def _agent_ok(item: dict[str, Any]) -> bool:
        if not agent:
            return True
        item_agent = str(item.get("source_agent") or "")
        if not item_agent and ":" in str(item.get("session_key") or ""):
            prefix = str(item.get("session_key") or "").split(":", 1)[0]
            if prefix in ("agy", "codex"):
                item_agent = prefix
        return not item_agent or item_agent == agent

    matches = [
        item for item in sessions
        if _agent_ok(item)
        and (item.get("session_key") == session or item.get("session_key", "").split(":", 1)[-1] == session)
    ]
    if len(matches) > 1 and agent:
        prefixed = f"{agent}:{session}"
        exact_agent = [
            item for item in matches
            if item.get("session_key") == prefixed or item.get("source_agent") == agent
        ]
        if len(exact_agent) == 1:
            return exact_agent[0]["session_key"]
    if len(matches) > 1:
        raise ValueError("session ID matches multiple agents; specify --agent")
    if matches:
        return matches[0]["session_key"]
    return f"{agent}:{session}" if agent and not session.startswith(agent + ":") else session


def _is_scan_noop(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    if result.get("status") != "ok":
        return False
    if result.get("error") or result.get("errors"):
        return False
    for key in ("processed", "written", "skipped", "ignored", "failed", "pending_failures", "deferred"):
        if int(result.get(key) or 0) != 0:
            return False
    return True

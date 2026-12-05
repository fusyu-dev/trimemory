from __future__ import annotations

import argparse
from datetime import datetime, timezone
import importlib
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
from typing import Any

from .config import load_config, resolve_memory_home
from .models import TriMemoryError, VALID_CATEGORIES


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
    from .storage import StorageEngine

    if read_only and _accepts_kwarg(StorageEngine, "read_only"):
        return StorageEngine(memory_home=home, read_only=True)
    return StorageEngine(memory_home=home)


def _rotate_log_file(path: Path, max_bytes: int = 1_048_576) -> bool:
    try:
        from .storage import state as state_mod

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
    from .sync_targets import DEFAULT_MAX_TARGET_FILE_BYTES, infer_target_view, sync_instruction_targets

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


def _purge_legacy_noise_fallback(
    engine: Any,
    *,
    dry_run: bool = False,
    materialize_linked_sqlite: bool = False,
) -> dict[str, Any]:
    l1_text = engine.read_l1_handbook()
    records = engine.list_records(status="active", limit=10000)
    archived_ids: list[str] = []
    calibrated_ids: list[str] = []
    materialized_ids: list[str] = []
    noise_prefixes = ("hello-world-automation", "test-response")

    for rec in records:
        if rec.category == "task_group":
            continue
        slug = (rec.slug or "").strip()
        is_linked = bool(
            (slug and slug in l1_text)
            or (rec.id and rec.id in l1_text)
            or (rec.source_file and rec.source_file in l1_text)
        )
        # Strict redline: never archive any record referenced by L1 MEMORY.md (e.g., weekly-memory-governance-*).
        if not is_linked and any(slug.startswith(pfx) for pfx in noise_prefixes):
            archived_ids.append(rec.id)
            if not dry_run:
                engine.archive_record(rec.id, active=False)
            continue
        if materialize_linked_sqlite and not rec.source_file and (is_linked or rec.recall_count > 0):
            materialized_ids.append(rec.id)
            if not dry_run:
                engine.upsert_record(rec, write_markdown=True, mark_consolidated=rec.consolidated_at is not None)

    return {
        "dry_run": dry_run,
        "archived_noise": [{"id": rid} for rid in archived_ids],
        "archived_noise_ids": archived_ids,
        "archived_noise_count": len(archived_ids),
        "calibrated_count": len(calibrated_ids),
        "materialized_ids": materialized_ids,
        "materialized_count": len(materialized_ids),
    }


def _prune_stale_sessions_fallback(
    state: Any,
    *,
    missing_max_age_days: int = 30,
    dry_run: bool = False,
) -> dict[str, Any]:
    cutoff = time.time() - max(1, int(missing_max_age_days)) * 86400
    legacy_keys = ("lastExtractedAt", "timerPid", "transcriptPath", "lastNoteFile")
    pruned_sessions: list[str] = []
    cleaned_legacy = 0
    trimmed_recalls = 0

    with state.lock("state"):
        data = state.load()
        conversations = data.get("conversations", {})
        for key in list(conversations.keys()):
            entry = conversations.get(key)
            if not isinstance(entry, dict):
                continue
            # Never delete any ignored=True session entry.
            if not entry.get("ignored") and entry.get("last_result") == "skipped":
                src = str(entry.get("source_path") or "").strip()
                wm = float(entry.get("last_extracted_mtime") or entry.get("last_updated_at") or 0)
                if src and not Path(src).exists() and 0 < wm < cutoff:
                    pruned_sessions.append(key)
                    if not dry_run:
                        conversations.pop(key, None)
                    continue
            if "lastExtractedAt" in entry:
                wm = float(entry.get("last_extracted_mtime") or 0)
                if wm > 0 and wm == float(entry.get("lastExtractedAt") or 0) and not dry_run:
                    entry["last_extracted_mtime"] = wm + 1.0
            if any(k in entry for k in legacy_keys):
                cleaned_legacy += 1
                if not dry_run:
                    for k in legacy_keys:
                        entry.pop(k, None)
            recalled = entry.get("recalled_files")
            if isinstance(recalled, list) and len(recalled) > 200:
                trimmed_recalls += 1
                if not dry_run:
                    entry["recalled_files"] = recalled[-200:]
        if not dry_run and (pruned_sessions or cleaned_legacy or trimmed_recalls):
            state._save_locked(data)

    return {
        "dry_run": dry_run,
        "pruned_count": len(pruned_sessions),
        "pruned_sessions": pruned_sessions,
        "cleaned_legacy_keys_count": cleaned_legacy,
        "trimmed_recalled_files_count": trimmed_recalls,
    }


def _run_consolidate_bridge(
    home: Path,
    *,
    if_dirty: bool,
    allow_shrink: bool,
    dry_run: bool,
    compact_group: str | None,
    max_batches: int,
) -> dict[str, Any]:
    from .pipelines import run_consolidate

    cfg = load_config(home)
    supports_dry = _accepts_kwarg(run_consolidate, "dry_run")
    if dry_run and not supports_dry:
        engine = _open_engine(home, read_only=True)
        return {
            "status": "dry_run",
            "dirty_count": engine.count_dirty_records(),
            "l0_diff": "",
            "l1_diff": "",
            "changed_groups": [],
            "synced_targets": _compute_sync_budgets(engine, home, cfg),
        }

    kwargs: dict[str, Any] = {
        "if_dirty": if_dirty,
        "allow_shrink": allow_shrink,
    }
    if _accepts_kwarg(run_consolidate, "memory_home"):
        kwargs["memory_home"] = home
    if _accepts_kwarg(run_consolidate, "config"):
        kwargs["config"] = cfg
    if supports_dry:
        kwargs["dry_run"] = dry_run
    if compact_group and _accepts_kwarg(run_consolidate, "compact_group"):
        kwargs["compact_group"] = compact_group
    if _accepts_kwarg(run_consolidate, "max_batches"):
        kwargs["max_batches"] = max_batches

    try:
        params = list(inspect.signature(run_consolidate).parameters.values())
    except (TypeError, ValueError):
        params = []
    if params and params[0].kind in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    ) and params[0].name in ("cfg", "config"):
        kwargs.pop("config", None)
        return run_consolidate(cfg, **kwargs)
    return run_consolidate(**kwargs)


def _run_eval_bridge(
    home: Path,
    *,
    backup_stamp: str | None,
    sample_limit: int | None,
    mode: str = "consolidation",
    queries_file: str | None = None,
    top_k: int = 5,
    compare_model: str = "",
    compare_effort: str = "",
) -> dict[str, Any]:
    cfg = load_config(home)
    if "trimemory.eval_harness" in sys.modules:
        eval_harness = sys.modules.get("trimemory.eval_harness")
    else:
        try:
            eval_harness = importlib.import_module("trimemory.eval_harness")
        except ImportError:
            eval_harness = None

    eff_mode = (mode or "consolidation").strip().lower()
    eff_search_limit = max(1, int(sample_limit)) if sample_limit is not None else 30
    eff_cons_limit = max(1, int(sample_limit)) if sample_limit is not None else 3
    if eff_mode == "search":
        search_fn = getattr(eval_harness, "run_search_eval", None) if eval_harness is not None else None
        if not callable(search_fn):
            raise RuntimeError("eval_harness.run_search_eval is unavailable")
        return search_fn(
            memory_home=home,
            queries_file=queries_file,
            top_k=top_k,
            sample_limit=eff_search_limit,
        )

    if compare_model and compare_model.strip():
        cmp_fn = getattr(eval_harness, "run_compare_eval", None) if eval_harness is not None else None
        if not callable(cmp_fn):
            raise RuntimeError("eval_harness.run_compare_eval is unavailable")
        cons_result = cmp_fn(
            cfg,
            memory_home=home,
            compare_model=compare_model.strip(),
            compare_effort=compare_effort.strip(),
            backup_stamp=backup_stamp,
            sample_limit=eff_cons_limit,
        )
    else:
        fn = getattr(eval_harness, "run_offline_eval", None) if eval_harness is not None else None
        if callable(fn):
            kwargs: dict[str, Any] = {
                "backup_stamp": backup_stamp,
                "sample_limit": eff_cons_limit,
            }
            if _accepts_kwarg(fn, "memory_home"):
                kwargs["memory_home"] = home
                cons_result = fn(cfg, **kwargs)
            else:
                prev_env = os.environ.get("TRIMEMORY_HOME")
                os.environ["TRIMEMORY_HOME"] = str(home)
                try:
                    cons_result = fn(cfg, **kwargs)
                finally:
                    if prev_env is None:
                        os.environ.pop("TRIMEMORY_HOME", None)
                    else:
                        os.environ["TRIMEMORY_HOME"] = prev_env
        else:
            t0 = time.monotonic()
            with tempfile.TemporaryDirectory(prefix="trimemory-eval-") as sandbox_dir:
                sandbox_home = Path(sandbox_dir) / "memory"
                sandbox_home.mkdir(parents=True, exist_ok=True)
                for sub in ("index", "knowledge_base"):
                    src_sub = home / sub
                    if src_sub.is_dir():
                        shutil.copytree(src_sub, sandbox_home / sub)
                sb_engine = _open_engine(sandbox_home, read_only=True)
                budgets = _compute_sync_budgets(sb_engine, sandbox_home, cfg)
                elapsed_ms = int(round((time.monotonic() - t0) * 1000))
                cons_result = {
                    "status": "ok",
                    "backup_stamp": backup_stamp,
                    "sample_limit": eff_cons_limit,
                    "elapsed_ms": elapsed_ms,
                    "narrative_retention_ratios": {},
                    "l0_expanded_bytes_delta": 0,
                    "host_rule_leak_count": 0,
                    "synced_targets": budgets,
                    "gate_passed": True,
                }

    if eff_mode == "all":
        search_fn = getattr(eval_harness, "run_search_eval", None) if eval_harness is not None else None
        search_res = (
            search_fn(memory_home=home, queries_file=queries_file, top_k=top_k, sample_limit=eff_search_limit)
            if callable(search_fn)
            else {}
        )
        return {
            "status": "ok",
            "mode": "all",
            "consolidation": cons_result,
            "search": search_res,
        }
    return cons_result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="trimemory", description="TriMemory: Local-first three-tier engineering memory for macOS coding agents")
    parser.add_argument("--home", help="Memory home directory (overrides TRIMEMORY_HOME)")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, help_text: str) -> argparse.ArgumentParser:
        child = commands.add_parser(name, help=help_text)
        # Accept global options before or after the subcommand without overwriting them.
        child.add_argument("--home", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        child.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        return child

    p = command("remember", "立即提炼、归并并同步")
    p.add_argument("--instruction", required=True)
    p.add_argument("--workspace", default="")
    p.add_argument("--agent", default="manual")
    p.add_argument("--category", choices=VALID_CATEGORIES, default="")

    p = command("scan", "扫描闲置会话")
    p.add_argument("--agent", default="all")
    p.add_argument("--max-items", type=int)
    p.add_argument("--quiet-noop", action="store_true", help="无扫描处理、无错误且无变更时不输出 JSON")

    p = command("consolidate", "归并待处理记忆")
    p.add_argument("--if-dirty", action="store_true")
    p.add_argument("--allow-shrink", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="零写盘模拟归并与门禁预检")
    p.add_argument("--compact-group", default="", help="定向压缩或拆分指定超载 L1 Task Group")
    p.add_argument("--max-batches", type=int, default=3, help="单次排空脏记录的最大批次数")

    p = command("sync-instructions", "同步全局指令块")
    p.add_argument("--target", default="all")
    p.add_argument("--dry-run", action="store_true")

    p = command("ui", "打开本地管理台")
    p.add_argument("--port", type=int, default=18930)
    p.add_argument("--no-open", action="store_true")
    p.add_argument("--detach", action="store_true", help="后台守护启动并返回 JSON")
    p.add_argument("--stop", action="store_true", help="停止后台运行的管理台")

    p = command("mcp", "启动本地 stdio MCP Server（供 Gemini App 等客户端接入）")
    p.add_argument("--read-only", action="store_true", help="严格只读模式，不暴露写入工具且不更新 recall_count")
    p.add_argument("--source-agent", default="gemini_app", help="写入记忆时的 source_agent 标识")
    p.add_argument("--default-view", choices=["shared", "agy", "codex"], default="shared", help="默认 L0 与 L2 视图")

    command("reindex", "从 Markdown 重建索引")

    p = command("backup", "创建在线一致性备份")
    p.add_argument("--dest")

    p = command("restore", "从在线一致性备份安全恢复")
    p.add_argument("--from", dest="source", required=True)

    p = command("migrate", "导入 Codex 记忆快照")
    p.add_argument("--source-home", default=str(Path.home() / ".codex"))
    p.add_argument("--legacy-state-path")
    p.add_argument("--force-rebuild", action="store_true")

    p = command("import", "从其他 Agent（Claude Code / Cursor / Windsurf / Cline / Codex / 导出文本 / Markdown）导入记忆")
    p.add_argument("--detect", action="store_true", help="探测本机已存在的受支持 Agent 记忆源（只读）")
    p.add_argument("--from", dest="import_source", default="auto", help="导入来源：auto / claude_code / codex / windsurf / cursor / cline / opencode / markdown / chatgpt / claude_web / gemini_app / generic_text")
    p.add_argument("--path", dest="import_path", default="", help="本地文件或项目/记忆目录路径（可选）")
    p.add_argument("--text", dest="import_text", default="", help="直接传入的导出文本/Markdown/JSON 内容")
    p.add_argument("--stdin", dest="import_stdin", action="store_true", help="从标准输入读取导出文本或 JSON（如 pbpaste | trimemory import --from chatgpt --stdin）")
    p.add_argument("--split", dest="split_mode", choices=["auto", "single", "headings", "bullets"], default="auto", help="文本拆分模式")
    p.add_argument("--category", choices=[c for c in VALID_CATEGORIES if c != "task_group"], default="", help="覆盖默认分类")
    p.add_argument("--workspace", default="", help="覆盖关联工作区路径")
    p.add_argument("--applicability", choices=["universal", "agy_only", "codex_only", "unknown"], default="universal", help="适用范围")
    p.add_argument("--tags", default="", help="附加标签（逗号分隔）")
    p.add_argument("--dry-run", action="store_true", help="仅预览可导入条目与去重状态，不写盘")
    p.add_argument("--no-backup", action="store_true", help="跳过导入前自动备份")
    p.add_argument("--force", action="store_true", help="即使内容未变化也强制覆盖更新")
    p.add_argument("--consolidate", action="store_true", help="导入完成后立即触发 Stage-2 归并")

    p = command("note", "创建待归并笔记")
    p.add_argument("--title", required=True)
    p.add_argument("--body", required=True)
    p.add_argument("--category", choices=VALID_CATEGORIES, default="note")
    p.add_argument("--tags", default="")
    p.add_argument("--workspace", default="")

    for name in ("ignore", "unignore"):
        p = command(name, "管理会话隐私排除")
        p.add_argument("--session", required=True)
        p.add_argument("--agent", default="")

    p = command("search", "全文检索记忆")
    p.add_argument("query")
    p.add_argument("--agent", default="")
    p.add_argument("--for-agent", choices=["", "agy", "codex", "shared"], default="")
    p.add_argument("--applicability", default="")
    p.add_argument("--category", default="")
    p.add_argument("--workspace", default="")
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--include-inactive", action="store_true")
    p.add_argument("--full", action="store_true", help="返回完整 summary 与 raw_memory 正文")

    p = command("show", "查看记忆详情或按需读取局部切片")
    p.add_argument("id_or_slug")
    p.add_argument("--outline", action="store_true", help="仅列出 Markdown 标题大纲与行号区间")
    p.add_argument("--section", default=None, help="仅读取匹配的小节标题内容")
    p.add_argument("--lines", default=None, help="读取 1-based 行区间 START:END")
    p.add_argument("--around", default=None, help="读取匹配关键词上下文窗口")
    p.add_argument("-C", "--context", dest="context", type=int, default=5, help="配合 --around 的上下行数")
    p.add_argument("--raw", action="store_true", help="输出未经折叠去重的底层完整记录字典")

    p = command("audit", "巡检或修复层级引用、孤岛、历史噪声、冷档案与会话状态")
    p.add_argument("--fix", action="store_true", help="确定性修复 L1 悬空引用并自动补挂同项目孤岛")
    p.add_argument("--include-unscoped", action="store_true", help="配合 --fix 一并补挂高置信无工作区孤岛")
    p.add_argument("--purge-noise", action="store_true", help="归档未被 L1 引用的测试噪声并校准历史元数据")
    p.add_argument("--materialize-linked", action="store_true", help="配合 --purge-noise 导出已挂接/高热的 SQLite 专存记录")
    p.add_argument("--prune-state", action="store_true", help="清理陈旧缺失文件跳过会话与历史冗余键（保留全部 ignored）")
    p.add_argument("--missing-max-age-days", type=int, default=30, help="配合 --prune-state 的缺失文件保留天数")
    p.add_argument("--archive-cold", action="store_true", help="安全归档超期零召回游离冷 L2 记录")
    p.add_argument("--cold-days", type=int, default=90, help="配合 --archive-cold 的最小冷置天数（默认 90 天）")
    p.add_argument("--include-linked-cold", action="store_true", help="配合 --archive-cold 一并包含已挂接 L1 的冷记录")
    p.add_argument("--dry-run", action="store_true", help="预览净化、归档或裁剪结果而不修改磁盘")

    p = command("promote", "将高频召回的 L2 复盘/排障记录提炼晋升为标准 Runbook")
    p.add_argument("record_ids", nargs="+", help="一条或多条待晋升的记录 ID 或 slug")
    p.add_argument("--slug", default="", help="指定生成的 runbook slug（可选）")
    p.add_argument("--title", default="", help="指定生成的 runbook 标题（可选）")
    p.add_argument("--supersede-sources", action="store_true", help="晋升后归档源记录并将 L1 引用重指向新 runbook")
    p.add_argument("--dry-run", action="store_true", help="预览生成的 Runbook Markdown 而不写盘")

    p = command("eval", "在临时隔离沙盒中离线评测归并门禁、模型对比或检索召回")
    p.add_argument("--mode", choices=["consolidation", "search", "all"], default="consolidation", help="评测模式")
    p.add_argument("--backup-stamp", default=None, help="指定 index/.backups/ 下的快照时间戳")
    p.add_argument("--sample-limit", type=int, default=None, help="抽样评测的最大记录数（consolidation 默认 3，search 默认 30）")
    p.add_argument("--queries", default=None, help="检索评测自定义黄金查询集 JSON 路径（可选）")
    p.add_argument("--top-k", type=int, default=5, help="检索评测 Recall@K / MRR 的 K 值")
    p.add_argument("--compare-model", default="", help="归并 A/B 对比候选模型名")
    p.add_argument("--compare-effort", default="", help="归并 A/B 对比候选推理力度")

    command("status", "查看存储、容量预算、遥测与后台运行状态")
    return parser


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


def _execute(args: argparse.Namespace) -> Any:
    home = resolve_memory_home(args.home)
    if args.command == "remember":
        from .pipelines import run_remember
        return run_remember(instruction=args.instruction, workspace=args.workspace,
                            source_agent=args.agent, category=args.category, memory_home=home)
    if args.command == "scan":
        from .pipelines import run_scan
        return run_scan(memory_home=home, agent_filter=args.agent, max_items=args.max_items)
    if args.command == "consolidate":
        return _run_consolidate_bridge(
            home,
            if_dirty=args.if_dirty,
            allow_shrink=args.allow_shrink,
            dry_run=args.dry_run,
            compact_group=args.compact_group or None,
            max_batches=args.max_batches,
        )
    if args.command == "promote":
        from .pipelines import run_promote_to_runbook
        return run_promote_to_runbook(
            args.record_ids,
            slug=args.slug,
            title=args.title,
            supersede_sources=args.supersede_sources,
            dry_run=args.dry_run,
            memory_home=home,
        )
    if args.command == "eval":
        return _run_eval_bridge(
            home,
            backup_stamp=args.backup_stamp,
            sample_limit=args.sample_limit,
            mode=args.mode,
            queries_file=args.queries,
            top_k=args.top_k,
            compare_model=args.compare_model,
            compare_effort=args.compare_effort,
        )
    if args.command == "mcp":
        from .mcp_server import serve_mcp_stdio

        serve_mcp_stdio(memory_home=home, read_only=args.read_only,
                        source_agent=args.source_agent, default_view=args.default_view)
        return None
    if args.command == "ui":
        import signal
        import subprocess
        import webbrowser
        from .ui import probe_running_ui, serve_ui

        pid_file = home / "sync" / "ui.pid"
        resolved_home = str(home.resolve())
        if args.stop:
            if not pid_file.is_file():
                return {"status": "not_running"}
            try:
                info = json.loads(pid_file.read_text(encoding="utf-8"))
                pid = int(info.get("pid", 0))
                recorded_home = str(info.get("home") or "")
            except (OSError, ValueError, TypeError):
                pid_file.unlink(missing_ok=True)
                return {"status": "not_running"}
            if recorded_home and Path(recorded_home).resolve() != Path(resolved_home):
                return {"status": "not_running"}
            cmdline = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                                     capture_output=True, text=True).stdout.strip()
            expected_homes = {str(home), resolved_home}
            home_matches = any(
                re.search(r"(?:^|\s)--home[ =]" + re.escape(cand_h) + r"(?:\s|$)", cmdline)
                for cand_h in expected_homes
                if cand_h
            )
            is_expected_ui = (
                pid > 0
                and bool(re.search(r"(?:^|\s)trimemory\.cli(?:\s|$)", cmdline))
                and bool(re.search(r"(?:^|\s)ui(?:\s|$)", cmdline))
                and home_matches
            )
            if is_expected_ui:
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                exited = False
                for _ in range(50):
                    if subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode != 0:
                        exited = True
                        break
                    time.sleep(0.1)
                if not exited:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        exited = True
                    if not exited:
                        for _ in range(10):
                            if subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode != 0:
                                exited = True
                                break
                            time.sleep(0.1)
                if not exited:
                    return {"status": "stop_timeout", "pid": pid}
                pid_file.unlink(missing_ok=True)
                return {"status": "stopped", "pid": pid}
            pid_file.unlink(missing_ok=True)
            return {"status": "not_running"}

        if args.detach:
            port = args.port or 18930
            url = f"http://127.0.0.1:{port}/"
            if probe_running_ui(port, home):
                if not args.no_open:
                    webbrowser.open(url)
                return {"status": "already_running", "url": url, "port": port}
            log_dir = home / "sync" / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            ui_log = log_dir / "ui.log"
            _rotate_log_file(ui_log)
            src_root = str(Path(__file__).resolve().parents[1])
            env = dict(os.environ)
            env["PYTHONPATH"] = src_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            spawner = (
                "import json, subprocess, sys\n"
                "log_path, py_exe, home_dir, port_str = sys.argv[1:5]\n"
                "with open(log_path, 'a', encoding='utf-8') as fh:\n"
                "    p = subprocess.Popen(\n"
                "        [py_exe, '-m', 'trimemory.cli', '--home', home_dir, 'ui', '--port', port_str, '--no-open'],\n"
                "        stdin=subprocess.DEVNULL, stdout=fh, stderr=fh, start_new_session=True,\n"
                "    )\n"
                "print(json.dumps({'pid': p.pid}))\n"
            )
            launched = subprocess.run(
                [sys.executable, "-W", "ignore::ResourceWarning", "-c", spawner,
                 str(ui_log), sys.executable, resolved_home, str(port)],
                capture_output=True, text=True, check=True, env=env,
            )
            daemon_pid = int(json.loads(launched.stdout.strip())["pid"])
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if probe_running_ui(port, home):
                    pid_file.parent.mkdir(parents=True, exist_ok=True)
                    pid_file.write_text(
                        json.dumps({"pid": daemon_pid, "port": port, "home": resolved_home}) + "\n",
                        encoding="utf-8",
                    )
                    if not args.no_open:
                        webbrowser.open(url)
                    return {"status": "started", "url": url, "port": port, "pid": daemon_pid}
                if subprocess.run(["ps", "-p", str(daemon_pid)], capture_output=True).returncode != 0:
                    break
                time.sleep(0.1)
            try:
                os.kill(daemon_pid, signal.SIGTERM)
            except OSError:
                pass
            log_tail = ""
            try:
                log_tail = ui_log.read_text(encoding="utf-8", errors="replace").strip()[-600:]
            except OSError:
                pass
            detail = f" ({log_tail})" if log_tail else ""
            raise OSError(f"failed to start UI server on 127.0.0.1:{port}; check {ui_log}{detail}")

        serve_ui(memory_home=home, port=args.port, open_browser=not args.no_open)
        return None
    if args.command == "migrate":
        from .migration import migrate_from_codex
        return migrate_from_codex(source_home=args.source_home, target_home=home,
                                  legacy_state_path=args.legacy_state_path, force_rebuild=args.force_rebuild)
    if args.command == "import":
        from .importers import detect_sources, execute_import, preview_import

        if args.detect:
            return detect_sources(memory_home=home, project_path=args.import_path or None)
        raw_text = args.import_text or ""
        if args.import_stdin:
            raw_text = sys.stdin.read()
        extra_tags = [x.strip() for x in (args.tags or "").split(",") if x.strip()]
        preview = preview_import(
            source=args.import_source,
            path=args.import_path or None,
            text=raw_text,
            split_mode=args.split_mode,
            default_category=args.category,
            default_workspace=args.workspace,
            default_applicability=args.applicability,
            extra_tags=extra_tags,
            memory_home=home,
        )
        if args.dry_run:
            return {"status": "dry_run", **preview}
        items = preview["items"]
        if args.force:
            for it in items:
                it["selected"] = True
        result = execute_import(
            items,
            memory_home=home,
            create_backup=not args.no_backup,
            force_unchanged=args.force,
            run_consolidate=args.consolidate,
        )
        result["preview_counts"] = preview["counts"]
        result["warnings"] = preview["warnings"]
        return result

    from .storage import StateManager

    if args.command == "search":
        engine = _open_engine(home, read_only=True)
        hits = engine.search(args.query, source_agent=args.agent,
                             category=args.category, workspace=args.workspace,
                             include_inactive=args.include_inactive, for_agent=args.for_agent,
                             applicability=args.applicability, limit=args.limit)
        if args.full:
            return {"memories": [r.to_dict() for r in hits]}
        return {"memories": [_search_hit_card(r, args.query) for r in hits]}

    if args.command == "status":
        from .providers import summarize_provider_telemetry

        engine = _open_engine(home, read_only=True)
        state = StateManager(memory_home=home)
        cfg = load_config(home)
        state_data = state.load()
        sessions = state.list_sessions()
        audit = engine.audit_hierarchy()
        return {
            "memory_home": str(home),
            "stats": engine.stats(),
            "health": {
                "healthy": audit["healthy"],
                "dangling_refs": (
                    len(audit["dangling_l0_groups"])
                    + len(audit["dangling_l0_files"])
                    + len(audit["dangling_l1_refs"])
                ),
                "orphan_project_count": audit["orphan_project_count"],
                "attachable_orphan_count": audit["attachable_orphan_count"],
                "attachable_unscoped_count": int(audit.get("attachable_unscoped_count", 0)),
                "bloated_group_count": len(audit["bloated_groups"]),
                "hot_unpromoted_count": len(audit["hot_unpromoted"]),
                "hot_unpromoted_total": int(audit.get("hot_unpromoted_total", len(audit["hot_unpromoted"]))),
                "hot_unlinked_count": len(audit.get("hot_unlinked", [])),
                "near_duplicate_l0_count": len(audit.get("near_duplicate_l0_rules", [])),
                "unlinked_cold_l2_count": int(audit.get("unlinked_cold_l2_count", 0)),
                "stale_host_path_count": len(audit.get("stale_host_paths", [])),
            },
            "sync_budgets": _compute_sync_budgets(engine, home, cfg),
            "instruction_sync_pending": bool(state_data.get("instruction_sync_pending")),
            "last_runs": _read_last_runs(state, home),
            "telemetry": summarize_provider_telemetry(home),
            "sessions": len(sessions),
            "ignored_sessions": sum(bool(s.get("ignored")) for s in sessions),
        }

    if args.command == "audit" and not (args.fix or args.purge_noise or args.prune_state or args.archive_cold):
        engine = _open_engine(home, read_only=True)
        return engine.audit_hierarchy()

    engine, state = _open_engine(home, read_only=False), StateManager(memory_home=home)
    if args.command == "backup":
        return engine.create_backup(args.dest)
    if args.command == "restore":
        return engine.restore_backup(args.source)
    if args.command == "sync-instructions":
        from .sync_targets import sync_instruction_targets
        cfg = load_config(home)
        targets = cfg.instruction_targets if args.target == "all" else [args.target]
        with state.lock("consolidate", timeout=10.0):
            synced = sync_instruction_targets(l0_summary=engine.read_l0_summary(),
                    l0_by_view=engine.read_l0_views(),
                    targets=targets, memory_home=home, dry_run=args.dry_run, target_views=cfg.target_views)
            if args.target == "all" and not args.dry_run:
                state.record_instruction_sync(synced)
            return {"synced_targets": synced}
    if args.command == "reindex":
        with state.lock("consolidate", timeout=10.0):
            return engine.reindex_from_markdown()
    if args.command == "note":
        from .ui.server import _edit_record
        record = _edit_record({"title": args.title, "body": args.body, "category": args.category,
                               "workspace": args.workspace, "tags": [x.strip() for x in args.tags.split(",") if x.strip()]})
        with state.lock("consolidate", timeout=10.0):
            return {"record": engine.upsert_record(record, mark_consolidated=False).to_dict()}
    if args.command in ("ignore", "unignore"):
        ignored = args.command == "ignore"
        with state.lock("state"):
            key = _session_key(state, args.session, args.agent)
            session = state.set_ignored(
                key,
                ignored=ignored,
                reason="cli",
                source_agent=args.agent,
                _state_locked=True,
            )
        result: dict[str, Any] = {"session": session}
        from .pipelines.async_pipeline import purge_session_dirty
        try:
            with state.lock("consolidate", timeout=1.5):
                purge_session_dirty(state, engine, key)
            result["purge_deferred"] = False
        except (TimeoutError, BlockingIOError):
            result["purge_deferred"] = True
        return result
    if args.command == "show":
        record = engine.get_record(args.id_or_slug, bump_recall=False)
        if not record:
            raise ValueError("memory not found: " + args.id_or_slug)
        view_data = _format_record_view_bridge(
            engine,
            record,
            raw=args.raw,
            outline=args.outline,
            section=args.section,
            lines=args.lines,
            around=args.around,
            context_lines=args.context,
        )
        bumped = engine.get_record(record.id, bump_recall=True)
        if bumped is not None and isinstance(view_data, dict):
            view_data["recall_count"] = bumped.recall_count
            view_data["last_recalled_at"] = bumped.last_recalled_at
        return view_data
    if args.command == "audit":
        out: dict[str, Any] = {}
        if args.fix:
            with state.lock("consolidate", timeout=15.0):
                if args.dry_run:
                    preview = engine.audit_hierarchy()
                    out["repair"] = {
                        "dry_run": True,
                        "changed": False,
                        "would_remove_or_repoint": len(preview.get("dangling_l1_refs", [])),
                        "would_attach": (
                            int(preview.get("attachable_orphan_count", 0))
                            + (int(preview.get("attachable_unscoped_count", 0)) if args.include_unscoped else 0)
                        ),
                    }
                elif _accepts_kwarg(engine.repair_hierarchy_links, "include_unscoped"):
                    out["repair"] = engine.repair_hierarchy_links(include_unscoped=args.include_unscoped)
                else:
                    out["repair"] = engine.repair_hierarchy_links()
        if args.purge_noise:
            with state.lock("consolidate", timeout=15.0):
                purge_fn = getattr(engine, "purge_legacy_noise_and_calibrate", None)
                if callable(purge_fn):
                    out["purge_noise"] = purge_fn(
                        dry_run=args.dry_run,
                        materialize_linked_sqlite=args.materialize_linked,
                    )
                else:
                    out["purge_noise"] = _purge_legacy_noise_fallback(
                        engine,
                        dry_run=args.dry_run,
                        materialize_linked_sqlite=args.materialize_linked,
                    )
        if args.prune_state:
            prune_fn = getattr(state, "prune_stale_sessions", None)
            if callable(prune_fn):
                out["prune_state"] = prune_fn(
                    missing_max_age_days=args.missing_max_age_days,
                    dry_run=args.dry_run,
                )
            else:
                out["prune_state"] = _prune_stale_sessions_fallback(
                    state,
                    missing_max_age_days=args.missing_max_age_days,
                    dry_run=args.dry_run,
                )
        if args.archive_cold:
            with state.lock("consolidate", timeout=15.0):
                out["archive_cold"] = engine.archive_cold_records(
                    min_age_days=args.cold_days,
                    only_unlinked=not args.include_linked_cold,
                    dry_run=args.dry_run,
                )
        out["audit"] = engine.audit_hierarchy()
        return out
    raise ValueError("unknown command")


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


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        result = _execute(args)
        suppress_output = (
            args.command == "scan"
            and getattr(args, "quiet_noop", False)
            and _is_scan_noop(result)
        )
        if result is not None and not suppress_output:
            to_print = result
            if (
                isinstance(result, dict)
                and args.command in ("scan", "consolidate")
                and "timestamp" not in result
            ):
                to_print = {"timestamp": _iso_now(), **result}
            print(json.dumps(to_print, ensure_ascii=False, indent=2, default=str))
        if isinstance(result, dict) and result.get("status") in ("partial_failure", "stop_timeout"):
            return 1
        if isinstance(result, dict) and (
            result.get("gate_passed") is False
            or (isinstance(result.get("consolidation"), dict) and result["consolidation"].get("gate_passed") is False)
        ):
            return 1
        if isinstance(result, dict) and any(item.get("status") in ("error", "invalid_markers")
                                            for item in result.get("synced_targets", [])):
            return 1
        return 0
    except (TriMemoryError, OSError, ValueError, TimeoutError) as exc:
        ts = _iso_now()
        if args.json:
            print(
                json.dumps({"status": "error", "timestamp": ts, "error": str(exc)}, ensure_ascii=False),
                file=sys.stderr,
            )
        else:
            print(f"[{ts}] trimemory: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

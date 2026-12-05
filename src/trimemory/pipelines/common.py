from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import inspect
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from ..hierarchy import workspaces_overlap
from ..models import MemoryRecord, Stage1ExtractionResult
from ..rules import extract_static_host_rules, extract_static_host_rules_by_view, section_rule_blocks
from ..storage.state import _safe_float, resolve_record_session, session_source_path
from ..sync_targets import sync_instruction_targets


_UNSET = object()


def _set_host_static_rules(strategy: Any, engine: Any, cfg: Any) -> None:
    lang_setter = getattr(strategy, "set_language", None)
    if callable(lang_setter):
        lang_setter(getattr(cfg, "language", "auto"))
    setter = getattr(strategy, "set_host_static_rules", None)
    if callable(setter):
        existing = list(dict.fromkeys(
            block for summary in engine.read_l0_views().values()
            for heading in ("General Tips", "User preferences")
            for block in section_rule_blocks(summary, heading)))
        static_rules = extract_static_host_rules(cfg.instruction_targets)
        by_view = extract_static_host_rules_by_view(
            cfg.instruction_targets, getattr(cfg, "target_views", None)
        )
        try:
            setter(static_rules, existing, by_view=by_view)
        except TypeError:
            setter(static_rules, existing)


def _record_from_result(result: Stage1ExtractionResult, *, record_id: str,
                        source_agent: str, workspace: str = "", category: str = "",
                        transcript_path: str = "") -> MemoryRecord:
    category = category or result.category or "rollout"
    if category == "task_group":
        raise ValueError("task_group content is maintained by Stage-2")
    slug = result.slug or re.sub(r"[^\w-]+", "-", record_id, flags=re.UNICODE).strip("-") or "memory"
    return MemoryRecord(
        id=record_id, source_agent=source_agent, slug=slug,
        category=category, title=result.title or slug,
        workspace=result.workspace if result.scope == "global" else (result.workspace or workspace), tags=list(result.tags),
        applicability=result.applicability,
        summary=result.rollout_summary, raw_memory=json.dumps(result.to_dict(), ensure_ascii=False),
        transcript_path=transcript_path,
    )


def _iso_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _rotate_log_if_needed(path: Path, max_bytes: int = 1_048_576) -> bool:
    from ..storage import state as state_mod

    rotator = getattr(state_mod, "rotate_log_file", None)
    if callable(rotator):
        return bool(rotator(path, max_bytes=max_bytes))
    try:
        if not path.is_file() or path.stat().st_size <= max_bytes:
            return False
        backup = path.with_name(path.name + ".1")
        data = path.read_bytes()
        backup.write_bytes(data)
        with path.open("r+b") as handle:
            handle.truncate(0)
        return True
    except OSError:
        return False


def _record_pipeline_run_summary(
    state: Any,
    kind: str,
    summary: dict[str, Any],
    *,
    fsync_fallback: bool = True,
) -> None:
    recorder = getattr(state, "record_run_summary", None)
    payload = dict(summary)
    payload.setdefault("timestamp", _iso_now())
    if callable(recorder):
        try:
            recorder(kind, payload)
        except Exception:
            pass
        return
    try:
        sync_dir = getattr(state, "sync_dir", None) or (Path(state.memory_home) / "sync")
        sync_dir.mkdir(parents=True, exist_ok=True)
        runs_path = sync_dir / "last_runs.json"
        with state.lock("state"):
            if runs_path.is_file():
                try:
                    raw = json.loads(runs_path.read_text(encoding="utf-8"))
                except (OSError, ValueError, TypeError):
                    raw = {}
            else:
                raw = {}
            data = raw if isinstance(raw, dict) else {}
            bucket = list(data.get(kind) or []) if isinstance(data.get(kind), list) else []
            bucket.append(payload)
            data[kind] = bucket[-10:]
            fd, tmp_name = tempfile.mkstemp(prefix=".last_runs.", suffix=".tmp", dir=str(sync_dir))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                    fh.flush()
                    if fsync_fallback:
                        os.fsync(fh.fileno())
                os.replace(tmp_name, runs_path)
            finally:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
    except Exception:
        pass


def _log_failure(home: Path, session_key: str, error: Exception) -> None:
    log = home / "sync" / "logs" / "scan.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    _rotate_log_if_needed(log)
    with log.open("a", encoding="utf-8") as handle:
        handle.write(f"{_iso_now()} {session_key}: {error}\n")


def _record_scan_failure(state: Any, home: Path, key: str, mtime: float, name: str,
                         path: Path, error: Exception, *, unignored_at: float,
                         state_locked: bool = False) -> None:
    _log_failure(home, key, error)
    retryable = bool(getattr(error, "retryable", False))
    retry_after_sec = getattr(error, "retry_after_sec", None)
    err_msg = str(error).strip()[:300]
    sig = inspect.signature(state.mark_scan_failed).parameters
    if "error" in sig:
        state.mark_scan_failed(
            key,
            mtime=mtime,
            source_agent=name,
            source_path=str(path),
            expected_unignored_at=unignored_at,
            retryable=retryable,
            retry_after_sec=retry_after_sec,
            error=err_msg,
            _state_locked=state_locked,
        )
        return
    state.mark_scan_failed(
        key,
        mtime=mtime,
        source_agent=name,
        source_path=str(path),
        expected_unignored_at=unignored_at,
        retryable=retryable,
        retry_after_sec=retry_after_sec,
        _state_locked=state_locked,
    )
    if err_msg:
        def _patch_err() -> None:
            data = state.load()
            convs = data["conversations"]
            entry = convs.get(state._key(convs, key))
            if isinstance(entry, dict) and float(entry.get("scan_failure_mtime") or 0) == mtime:
                entry["last_error"] = err_msg
                entry["last_failed_at"] = time.time()
                state._save_locked(data)

        if state_locked:
            _patch_err()
        else:
            with state.lock("state"):
                _patch_err()


def _active_records(engine: Any) -> list[MemoryRecord]:
    records: list[MemoryRecord] = []
    while True:
        page = engine.list_records(status="active", limit=250, offset=len(records))
        records.extend(page)
        if len(page) < 250:
            return records


def _passive_supersede_candidates(engine: Any, workspace: str, session_key: str, limit: int = 25) -> list[dict[str, str]]:
    if not (workspace or "").strip():
        return []
    out: list[dict[str, str]] = []
    for item in _active_records(engine):
        if item.category not in ("rollout", "troubleshooting", "note"):
            continue
        if item.id == session_key or item.id.startswith(session_key + "@"):
            continue
        if not (item.workspace or "").strip() or not workspaces_overlap(item.workspace, workspace):
            continue
        out.append({
            "id": item.id,
            "slug": item.slug,
            "category": item.category,
            "title": item.title,
            "summary": item.summary[:160],
        })
        if len(out) >= limit:
            break
    return out


def purge_session_dirty(state_mgr: Any, engine: Any, key: str) -> int:
    sessions = state_mgr.list_sessions()
    canonical_key = state_mgr._key({entry["session_key"]: entry for entry in sessions}, key)
    records: list[MemoryRecord] = []
    while True:
        page = engine.list_records(status="all", limit=250, offset=len(records))
        records.extend(page)
        if len(page) < 250:
            break
    dirty = []
    for record in records:
        entry = resolve_record_session(record, sessions, engine.memory_home)
        if (entry and entry.get("session_key") == canonical_key and
                (record.consolidated_at is None or record.updated_at > record.consolidated_at)):
            dirty.append(record)
    return sum(bool(engine.delete_record(record.id)) for record in dirty)


def sync_current_instructions(engine: Any, state: Any, cfg: Any) -> list[dict[str, Any]]:
    try:
        results = sync_instruction_targets(l0_summary=engine.read_l0_summary(),
                                          l0_by_view=engine.read_l0_views(),
                                          targets=cfg.instruction_targets, memory_home=engine.memory_home,
                                          target_views=cfg.target_views)
    except (OSError, ValueError) as exc:
        state.record_instruction_sync([{"status": "error", "error": str(exc)}])
        raise
    state.record_instruction_sync(results)
    return results


def finish_pending_consolidations(engine: Any, state: Any, cfg: Any, *, sync_targets: bool) -> dict[str, Any]:
    """Finish committed follow-up work without repeating the model call."""
    completed = superseded = deferred = 0
    synced: list[dict[str, Any]] = []
    for pending in engine.pending_consolidations():
        if pending["superseded_ids"]:
            superseded += engine.deactivate_by_slugs(pending["superseded_ids"], exact_ids=True)
            engine.finish_pending_retirements(pending["id"])
        if pending["sync_required"]:
            if not sync_targets:
                deferred += 1
                continue
            # Resolve through the async_pipeline facade so monkeypatches on
            # trimemory.pipelines.async_pipeline.sync_current_instructions apply.
            from . import async_pipeline as _ap
            synced.extend(_ap.sync_current_instructions(engine, state, cfg))
        engine.finish_pending_consolidation(pending["id"])
        completed += 1
    return {"completed": completed, "superseded_count": superseded,
            "deferred": deferred, "synced_targets": synced}


def _check_dirty_privacy(
    state: Any,
    engine: Any,
    records: list[MemoryRecord],
    cfg: Any,
    *,
    dry_run: bool = False,
) -> set[str]:
    """Caller holds state lock; repeat immediately before publishing model output."""
    from ..adapters import get_adapter
    sessions = state.list_sessions()
    blocked: set[str] = set()
    for record in records:
        entry = resolve_record_session(record, sessions, engine.memory_home)
        if entry and entry.get("ignored"):
            if not dry_run:
                purge_session_dirty(state, engine, entry["session_key"])
            blocked.add(record.id)
            continue
        unignored_ts = _safe_float((entry or {}).get("unignored_at"))
        if unignored_ts > 0:
            rec_ts = max(int(record.created_at or 0), int(record.updated_at or 0))
            if rec_ts > 0 and rec_ts <= int(unignored_ts):
                if not dry_run:
                    engine.delete_record(record.id)
                blocked.add(record.id)
                continue
        path = session_source_path(entry or {}) or record.transcript_path
        agent = (entry or {}).get("source_agent") or record.source_agent
        if not path:
            continue
        try:
            adapter = get_adapter(agent, cfg)
        except (KeyError, ValueError) as exc:
            if not dry_run:
                _log_failure(engine.memory_home, record.id, exc)
            blocked.add(record.id)
            continue
        if not Path(path).is_file():
            finder = getattr(adapter, "find_session_file", None)
            relocated = None
            if callable(finder):
                raw_key = (entry or {}).get("session_key") or record.id.split("@", 1)[0]
                candidates = [raw_key]
                if ":" not in raw_key and agent:
                    candidates.append(f"{agent}:{raw_key}")
                for cand_key in candidates:
                    try:
                        relocated = finder(cand_key)
                    except (OSError, ValueError):
                        relocated = None
                    if relocated is not None and Path(relocated).is_file():
                        break
                    relocated = None
            if relocated is not None:
                path = str(relocated)
                if not dry_run:
                    if record.transcript_path != path:
                        engine.upsert_record(
                            replace(record, transcript_path=path),
                            write_markdown=False,
                            preserve_consolidated=True,
                        )
                    if entry:
                        state.update_source_path(entry["session_key"], path, _state_locked=True)
            else:
                if not dry_run:
                    _log_failure(engine.memory_home, record.id, FileNotFoundError(path))
                blocked.add(record.id)
                continue
        try:
            parsed = adapter.parse_session(Path(path), unignored_at=_safe_float((entry or {}).get("unignored_at")))
        except (OSError, UnicodeError, ValueError) as exc:
            if not dry_run:
                _log_failure(engine.memory_home, record.id, exc)
            blocked.add(record.id)
            continue
        if parsed.has_nomem:
            if not dry_run:
                key = entry["session_key"] if entry else parsed.session_key
                _ignore_nomem(state, engine, parsed, key)
            blocked.add(record.id)
    return blocked


def _ignore_nomem(state_mgr: Any, engine: Any, session: Any, key: str) -> None:
    state_mgr.set_ignored(key, ignored=True, reason="nomem_marker",
                          source_agent=session.source_agent, source_path=session.source_path,
                          workspace=session.workspace, _state_locked=True)
    purge_session_dirty(state_mgr, engine, key)


def _text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _views_sha256(views: dict[str, str]) -> str:
    return _text_sha256(json.dumps(views, sort_keys=True, ensure_ascii=False))


def _cleanup_agy_cli_brains_best_effort(home: Path | None = None, cfg: Any = None) -> None:
    try:
        from ..providers import agy_cli as agy_cli_mod
        cleaner = getattr(agy_cli_mod, "cleanup_stale_agy_cli_brains", None)
        if not callable(cleaner):
            return
        sig = inspect.signature(cleaner)
        if not sig.parameters:
            cleaner()
            return
        brain_root: Path | None = None
        agy_dir = getattr(getattr(cfg, "ingest", None), "agy_brain_dir", "") if cfg is not None else ""
        if agy_dir:
            agy_path = Path(str(agy_dir)).expanduser()
            # Map `<base>/antigravity/brain` -> `<base>/antigravity-cli/brain` so sandboxed
            # configs/tests never touch the real host `~/.gemini/antigravity-cli/brain`.
            if len(agy_path.parts) >= 2 and agy_path.parts[-2:] == ("antigravity", "brain"):
                brain_root = agy_path.parent.parent / "antigravity-cli" / "brain"
            else:
                brain_root = agy_path.parent / "antigravity-cli" / "brain"
        kwargs: dict[str, Any] = {}
        if "brain_root" in sig.parameters:
            kwargs["brain_root"] = brain_root
        if "memory_home" in sig.parameters and home is not None:
            kwargs["memory_home"] = home
        cleaner(**kwargs)
    except Exception:
        pass

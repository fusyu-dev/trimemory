from __future__ import annotations

import contextlib
from dataclasses import replace
from datetime import datetime, timezone
import difflib
import hashlib
import inspect
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from ..config import load_config, resolve_memory_home
from ..hierarchy import (
    clean_group_narrative,
    parse_l1_groups,
    resolve_superseded_records,
    validate_l1_narratives,
    workspaces_overlap,
)
from ..models import MemoryRecord, ProviderError, SafetyGateError, Stage1ExtractionResult
from ..storage.state import _safe_float, resolve_record_session, session_source_path
from ..sync_targets import sync_instruction_targets
from ..rules import bullet_key, extract_static_host_rules, extract_static_host_rules_by_view, section_rule_blocks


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
            synced.extend(sync_current_instructions(engine, state, cfg))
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


def _record_session_recalled_files(
    state: Any,
    engine: Any,
    key: str,
    recalled_files: list[str] | None,
    *,
    recalled_at: int | None,
    unignored_at: float,
) -> None:
    if not recalled_files:
        return
    new_files = state.record_session_recalls(
        key,
        list(recalled_files),
        expected_unignored_at=unignored_at,
        _state_locked=True,
    )
    if new_files:
        engine.record_file_recalls(new_files, recalled_at=recalled_at)


def _retire_obsolete_window_siblings(engine: Any, key: str, surviving_ids: set[str]) -> int:
    stale_ids = [
        rec.id
        for rec in _active_records(engine)
        if (rec.id == key or rec.id.startswith(key + "@")) and rec.id not in surviving_ids
    ]
    if not stale_ids:
        return 0
    return engine.deactivate_by_slugs(stale_ids, reason="superseded", exact_ids=True)


def _commit_cached_final_window(
    *,
    home: Path,
    cfg: Any,
    engine: Any,
    state: Any,
    adapter: Any,
    name: str,
    key: str,
    path: Path,
    mtime: float,
    unignored_at: float,
    workspace: str,
    is_multi: bool,
    any_written: bool,
    last_saved_id: str | None,
    last_saved_file: str | None,
    cache_updates: dict[str, dict[str, Any]],
    valid_window_keys: set[str],
    surviving_ids: set[str],
) -> str:
    with state.lock("consolidate", timeout=10.0):
        try:
            latest = adapter.parse_session(path, unignored_at=unignored_at)
        except (OSError, UnicodeError, ValueError) as exc:
            _record_scan_failure(state, home, key, mtime, name, path, exc, unignored_at=unignored_at)
            return "failed"
        with state.lock("state"):
            cur_entry = state.get_session_state(key) or {}
            if cur_entry.get("ignored") or float(cur_entry.get("unignored_at") or 0) != unignored_at:
                return "skipped"
            if latest.has_nomem:
                _ignore_nomem(state, engine, latest, key)
                return "ignored"
            if latest.skip_reason or not state.should_scan(key, mtime, idle_seconds=cfg.ingest.idle_seconds):
                return "skipped"
            try:
                current_mtime = path.stat().st_mtime
            except OSError as exc:
                _record_scan_failure(
                    state, home, key, mtime, name, path, exc,
                    unignored_at=unignored_at, state_locked=True,
                )
                return "failed"
            if current_mtime != mtime:
                return "skipped"
            final_id = last_saved_id or cur_entry.get("record_id")
            final_file = last_saved_file or cur_entry.get("source_file")
            final_result = "written" if (any_written or final_id) else "noop_gate"
            committed = state.mark_extracted(
                key, mtime=mtime, source_agent=name, source_path=str(path),
                workspace=workspace, result=final_result,
                record_id=final_id, source_file=final_file,
                window_cache_updates=cache_updates,
                valid_window_keys=valid_window_keys,
                _state_locked=True,
            )
            if committed.get("committed"):
                recalled_ts = (
                    int(latest.source_mtime)
                    if getattr(latest, "source_mtime", 0) and latest.source_mtime > 0
                    else None
                )
                _record_session_recalled_files(
                    state, engine, key, getattr(latest, "recalled_files", None),
                    recalled_at=recalled_ts, unignored_at=unignored_at,
                )
                if is_multi:
                    _retire_obsolete_window_siblings(engine, key, surviving_ids)
                return "committed"
            return "skipped"


def _process_session_window(
    *,
    home: Path,
    cfg: Any,
    engine: Any,
    state: Any,
    adapter: Any,
    name: str,
    key: str,
    path: Path,
    mtime: float,
    unignored_at: float,
    win_session: Any,
    win_idx: int,
    total_windows: int,
    wkey: str,
    strategy: Any,
    provider: Any,
    prior_written_id: str | None,
    prior_written_file: str | None,
    any_prior_written: bool,
    prior_summaries: list[str] | None = None,
    window_sha: str = "",
    cache_updates: dict[str, dict[str, Any]] | None = None,
    valid_window_keys: set[str] | None = None,
    surviving_ids: set[str] | None = None,
) -> tuple[str, str | None, str | None]:
    """Process one turn window for a candidate session and persist window or final state."""
    is_last_window = win_idx == total_windows - 1
    is_multi = total_windows > 1
    try:
        set_cands = getattr(strategy, "set_stage1_candidates", None)
        if callable(set_cands):
            set_cands(_passive_supersede_candidates(engine, win_session.workspace, key))
        set_prior = getattr(strategy, "set_prior_window_summaries", None)
        if callable(set_prior):
            set_prior(list(prior_summaries or []))
        request = strategy.build_stage1_request(win_session)
        raw = provider.generate_structured(
            system_prompt=request.system_prompt,
            user_prompt=request.user_prompt,
            json_schema=request.json_schema,
            schema_name=request.schema_name,
            timeout_sec=cfg.stage1_provider.timeout_sec,
        )
        result = strategy.parse_stage1_result(raw, default_workspace=win_session.workspace)
    except ProviderError as exc:
        _record_scan_failure(state, home, key, mtime, name, path, exc, unignored_at=unignored_at)
        return "failed", None, None

    with state.lock("consolidate", timeout=10.0):
        try:
            latest = adapter.parse_session(path, unignored_at=unignored_at)
        except (OSError, UnicodeError, ValueError) as exc:
            _record_scan_failure(state, home, key, mtime, name, path, exc, unignored_at=unignored_at)
            return "failed", None, None
        # Every privacy entrypoint takes the state lock. Keep it through the
        # record write and watermark update, after acquiring consolidate.
        with state.lock("state"):
            current = state.get_session_state(key) or {}
            if current.get("ignored") or float(current.get("unignored_at") or 0) != unignored_at:
                return "skipped", None, None
            if latest.has_nomem:
                _ignore_nomem(state, engine, latest, key)
                return "ignored", None, None
            if latest.skip_reason or not state.should_scan(key, mtime, idle_seconds=cfg.ingest.idle_seconds):
                return "skipped", None, None
            try:
                current_mtime = path.stat().st_mtime
            except OSError as exc:
                _record_scan_failure(
                    state, home, key, mtime, name, path, exc,
                    unignored_at=unignored_at, state_locked=True,
                )
                return "failed", None, None
            if current_mtime != mtime:
                return "skipped", None, None
            recalled_ts = (
                int(latest.source_mtime)
                if getattr(latest, "source_mtime", 0) and latest.source_mtime > 0
                else None
            )
            if not result.should_retain:
                if is_multi and window_sha and cache_updates is not None:
                    cache_updates[wkey] = {"sha256": window_sha, "retained": False}
                if is_last_window:
                    final_id = prior_written_id or current.get("record_id")
                    final_file = prior_written_file or current.get("source_file")
                    final_result = "written" if (any_prior_written or final_id) else "noop_gate"
                    committed = state.mark_extracted(
                        key, mtime=mtime, source_agent=name, source_path=str(path),
                        workspace=win_session.workspace, result=final_result,
                        record_id=final_id, source_file=final_file,
                        window_cache_updates=cache_updates,
                        valid_window_keys=valid_window_keys,
                        _state_locked=True,
                    )
                    if committed.get("committed"):
                        _record_session_recalled_files(
                            state, engine, key, getattr(latest, "recalled_files", None),
                            recalled_at=recalled_ts, unignored_at=unignored_at,
                        )
                        if is_multi:
                            _retire_obsolete_window_siblings(engine, key, set(surviving_ids or ()))
                    return ("committed_noop_after_write" if any_prior_written else "skipped"), final_id, final_file
                state.mark_window_done(
                    key, wkey, mtime=mtime, source_agent=name, source_path=str(path),
                    expected_unignored_at=unignored_at,
                    window_cache_updates=cache_updates,
                    valid_window_keys=valid_window_keys,
                    _state_locked=True,
                )
                return "window_done", None, None

            if is_multi:
                slot_id = f"{key}@{wkey}"
                existing_slot = engine.get_record(slot_id)
                if existing_slot and (not existing_slot.is_active or existing_slot.clean_status != "active"):
                    record_id = f"{key}@{int(mtime * 1_000_000_000)}-{wkey}"
                else:
                    record_id = slot_id
            else:
                original = engine.get_record(key)
                last_id = current.get("record_id", "")
                last = (
                    engine.get_record(last_id)
                    if last_id and (last_id == key or last_id.startswith(key + "@"))
                    else None
                )
                if last and last.is_active and last.clean_status == "active":
                    record_id = last.id
                elif original and (not original.is_active or original.clean_status != "active"):
                    record_id = f"{key}@{int(mtime * 1_000_000_000)}"
                else:
                    record_id = key
            try:
                record = _record_from_result(
                    result, record_id=record_id, source_agent=name,
                    workspace=result.workspace, transcript_path=str(path),
                )
            except ValueError as exc:
                _record_scan_failure(
                    state, home, key, mtime, name, path, exc,
                    unignored_at=unignored_at, state_locked=True,
                )
                return "failed", None, None
            previous = engine.get_record(record_id)
            if previous and (not previous.is_active or previous.clean_status != "active"):
                from uuid import uuid4
                record.id += "-" + uuid4().hex[:8]
                previous = None
            if unignored_at > 0:
                min_post_ts = int(unignored_at) + 1
                record.created_at = max(record.created_at, min_post_ts)
                record.updated_at = max(record.updated_at, min_post_ts)
                record.valid_from = max(record.valid_from, min_post_ts)
            saved = engine.upsert_record(record, mark_consolidated=False)
            if is_multi and window_sha and cache_updates is not None:
                cache_updates[wkey] = {
                    "sha256": window_sha,
                    "retained": True,
                    "record_id": saved.id,
                    "source_file": saved.source_file,
                    "summary": saved.summary[:240],
                }
            try:
                if is_last_window:
                    committed = state.mark_extracted(
                        key, mtime=mtime, source_agent=name, source_path=str(path),
                        workspace=win_session.workspace, result="written",
                        record_id=saved.id, source_file=saved.source_file,
                        window_cache_updates=cache_updates,
                        valid_window_keys=valid_window_keys,
                        _state_locked=True,
                    )
                    if not committed.get("committed"):
                        if cache_updates is not None:
                            cache_updates.pop(wkey, None)
                        if previous:
                            engine.upsert_record(previous, preserve_consolidated=True)
                        else:
                            engine.delete_record(saved.id)
                        return "skipped", None, None
                    _record_session_recalled_files(
                        state, engine, key, getattr(latest, "recalled_files", None),
                        recalled_at=recalled_ts, unignored_at=unignored_at,
                    )
                    if is_multi:
                        _retire_obsolete_window_siblings(engine, key, set(surviving_ids or ()) | {saved.id})
                else:
                    state.mark_window_done(
                        key, wkey, mtime=mtime, source_agent=name, source_path=str(path),
                        expected_unignored_at=unignored_at,
                        window_cache_updates=cache_updates,
                        valid_window_keys=valid_window_keys,
                        _state_locked=True,
                    )
            except Exception:
                if cache_updates is not None:
                    cache_updates.pop(wkey, None)
                if previous:
                    engine.upsert_record(previous, preserve_consolidated=True)
                else:
                    engine.delete_record(saved.id)
                raise
            return "written", saved.id, saved.source_file


_NON_PRIVACY_SKIP_EXCLUDED = frozenset({"agy_headless_exec", "internal_recursive"})
_UNSET = object()


def _fast_should_scan(
    state: Any,
    state_cls: Any,
    key: str,
    mtime: float,
    *,
    idle_seconds: int,
    sessions: dict[str, Any],
) -> bool:
    sig = inspect.signature(state.should_scan).parameters
    if "sessions" in sig:
        return bool(state.should_scan(key, mtime, idle_seconds=idle_seconds, sessions=sessions))
    if type(state).should_scan is not state_cls.should_scan or "should_scan" in getattr(state, "__dict__", {}):
        return bool(state.should_scan(key, mtime, idle_seconds=idle_seconds))
    entry = sessions.get(state._key(sessions, key)) or {}
    wm = float(entry.get("last_extracted_mtime") or 0)
    threshold = (
        wm + 1.0
        if (
            wm > 0
            and (
                entry.get("legacy_integer_mtime")
                or ("lastExtractedAt" in entry and wm == float(entry.get("lastExtractedAt") or 0))
            )
        )
        else wm
    )
    return (
        not entry.get("ignored", False)
        and mtime > threshold
        and time.time() - mtime >= idle_seconds
    )


def _fast_scan_retry_due(
    state: Any,
    state_cls: Any,
    key: str,
    mtime: float,
    *,
    sessions: dict[str, Any],
) -> bool:
    sig = inspect.signature(state.scan_retry_due).parameters
    if "sessions" in sig:
        return bool(state.scan_retry_due(key, mtime, sessions=sessions))
    if type(state).scan_retry_due is not state_cls.scan_retry_due or "scan_retry_due" in getattr(state, "__dict__", {}):
        return bool(state.scan_retry_due(key, mtime))
    entry = sessions.get(state._key(sessions, key)) or {}
    if float(entry.get("scan_failure_mtime") or 0) != mtime:
        return True
    return time.time() >= float(entry.get("scan_retry_after") or 0)


def run_scan(*, memory_home: str | Path | None = None, agent_filter: str = "all",
             max_items: int | None = None, config: Any = None,
             provider_override: Any = None) -> dict[str, Any]:
    if os.environ.get("TRIMEMORY_INTERNAL") == "1" or os.environ.get("AGY_MEMORY_INTERNAL") == "1":
        return {"status": "skipped_internal"}
    from ..adapters import base as adapters_base, get_adapter
    from ..providers import create_provider
    from ..storage import StateManager, StorageEngine
    from ..strategies import get_strategy

    t0 = time.perf_counter()
    home = resolve_memory_home(memory_home)
    cfg = config or load_config(home)
    _cleanup_agy_cli_brains_best_effort(home=home, cfg=cfg)
    engine, state = StorageEngine(memory_home=home), StateManager(memory_home=home)
    candidates = []
    for name in cfg.ingest.enabled_adapters:
        if agent_filter != "all" and name != agent_filter:
            continue
        adapter = get_adapter(name, cfg)
        try:
            setattr(adapter, "memory_home", home)
        except AttributeError:
            pass
        candidates.extend((mtime, str(key), Path(path), adapter, name)
                          for key, path, mtime in adapter.discover_files())
    sessions = state.load()["conversations"]
    def candidate_priority(item: tuple[Any, ...]) -> tuple[Any, ...]:
        mtime, key, path, _, _ = item
        entry = sessions.get(state._key(sessions, key), {})
        failed_version = float(entry.get("scan_failure_mtime") or 0) == mtime
        # New or changed sessions get a turn even when failed versions are due again.
        return failed_version, mtime, key, str(path)
    candidates.sort(key=candidate_priority)
    limit = cfg.ingest.max_scan_per_run if max_items is None else max_items
    if limit < 0:
        raise ValueError("max_items must be non-negative")
    counts = {"processed": 0, "written": 0, "skipped": 0, "ignored": 0, "failed": 0, "deferred": 0}
    strategy = provider = None
    iter_windows = getattr(adapters_base, "iter_turn_windows", None)
    window_sha_fn = getattr(adapters_base, "window_content_sha256", None)
    for mtime, key, path, adapter, name in candidates:
        if counts["processed"] >= limit:
            break
        if not _fast_should_scan(state, StateManager, key, mtime, idle_seconds=cfg.ingest.idle_seconds, sessions=sessions):
            continue
        if not _fast_scan_retry_due(state, StateManager, key, mtime, sessions=sessions):
            counts["deferred"] += 1
            continue
        can_commit, unignored_at = state.can_commit_session(key)
        if not can_commit:
            continue
        counts["processed"] += 1
        try:
            session = adapter.parse_session(path, unignored_at=unignored_at)
        except (OSError, UnicodeError, ValueError) as exc:
            _record_scan_failure(state, home, key, mtime, name, path, exc, unignored_at=unignored_at)
            counts["failed"] += 1
            continue
        if session.skip_reason:
            recalled_list = getattr(session, "recalled_files", None)
            if (
                recalled_list
                and not session.has_nomem
                and session.skip_reason not in _NON_PRIVACY_SKIP_EXCLUDED
            ):
                with state.lock("state"):
                    cur_entry = state.get_session_state(key) or {}
                    if not cur_entry.get("ignored") and float(cur_entry.get("unignored_at") or 0) == unignored_at:
                        recalled_ts = (
                            int(session.source_mtime)
                            if getattr(session, "source_mtime", 0) and session.source_mtime > 0
                            else None
                        )
                        _record_session_recalled_files(
                            state,
                            engine,
                            key,
                            recalled_list,
                            recalled_at=recalled_ts,
                            unignored_at=unignored_at,
                        )
            state.mark_skipped(key, mtime=mtime, reason=session.skip_reason,
                               source_agent=name, source_path=str(path))
            counts["skipped"] += 1
            continue
        if session.has_nomem:
            with state.lock("consolidate", timeout=10.0):
                with state.lock("state"):
                    current = state.get_session_state(key) or {}
                    if current.get("ignored") or float(current.get("unignored_at") or 0) != unignored_at:
                        counts["skipped"] += 1
                        continue
                    _ignore_nomem(state, engine, session, key)
            counts["ignored"] += 1
            continue
        if unignored_at:
            # Some adapters return the whole transcript even after an opt-out.
            # Unknown timestamps cannot establish that a turn is newer than unignore.
            session.turns = [turn for turn in session.turns
                             if turn.timestamp and turn.timestamp > unignored_at]
        if not session.turns:
            with state.lock("consolidate", timeout=10.0):
                with state.lock("state"):
                    cur_entry = state.get_session_state(key) or {}
                    if not cur_entry.get("ignored") and float(cur_entry.get("unignored_at") or 0) == unignored_at:
                        committed = state.mark_extracted(
                            key, mtime=mtime, source_agent=name, source_path=str(path),
                            workspace=session.workspace, result="noop_empty",
                            valid_window_keys=set(), _state_locked=True,
                        )
                        if committed.get("committed"):
                            recalled_ts = (
                                int(session.source_mtime)
                                if getattr(session, "source_mtime", 0) and session.source_mtime > 0
                                else None
                            )
                            _record_session_recalled_files(
                                state, engine, key, getattr(session, "recalled_files", None),
                                recalled_at=recalled_ts, unignored_at=unignored_at,
                            )
            counts["skipped"] += 1
            continue
        windows = list(iter_windows(session.turns)) if callable(iter_windows) else [session.turns]
        if not windows:
            windows = [session.turns]
        is_multi = len(windows) > 1
        valid_wkeys = {f"w{idx}" for idx in range(len(windows))} if is_multi else set()
        done = state.done_windows(key, mtime) if is_multi else set()
        wcache = state.window_cache(key, expected_unignored_at=unignored_at) if is_multi else {}
        any_written = False
        last_saved_id: str | None = None
        last_saved_file: str | None = None
        surviving_window_record_ids: set[str] = set()
        prior_summaries: list[str] = []
        cache_updates: dict[str, dict[str, Any]] = {}
        for win_idx, win_turns in enumerate(windows):
            wkey = f"w{win_idx}"
            is_last_window = win_idx == len(windows) - 1
            wsha = window_sha_fn(win_turns) if (is_multi and callable(window_sha_fn)) else ""
            if wkey in done:
                cached_done = wcache.get(wkey)
                done_rec_id = (
                    str(cached_done["record_id"])
                    if isinstance(cached_done, dict) and cached_done.get("retained") and cached_done.get("record_id")
                    else (f"{key}@{wkey}" if cached_done is None else "")
                )
                if done_rec_id:
                    rec = engine.get_record(done_rec_id)
                    if rec and rec.is_active == 1 and rec.clean_status == "active":
                        any_written = True
                        last_saved_id = rec.id
                        last_saved_file = rec.source_file
                        surviving_window_record_ids.add(rec.id)
                        sum_text = str((cached_done or {}).get("summary") or rec.summary[:240] or "")
                        if sum_text:
                            prior_summaries.append(sum_text)
                if is_last_window:
                    status = _commit_cached_final_window(
                        home=home, cfg=cfg, engine=engine, state=state, adapter=adapter,
                        name=name, key=key, path=path, mtime=mtime, unignored_at=unignored_at,
                        workspace=session.workspace, is_multi=is_multi,
                        any_written=any_written, last_saved_id=last_saved_id, last_saved_file=last_saved_file,
                        cache_updates=cache_updates, valid_window_keys=valid_wkeys,
                        surviving_ids=surviving_window_record_ids,
                    )
                    if status in ("failed", "ignored", "skipped"):
                        counts[status] += 1
                        break
                continue
            cached = wcache.get(wkey) if (is_multi and wsha) else None
            cache_hit = False
            if isinstance(cached, dict) and cached.get("sha256") == wsha:
                if cached.get("retained"):
                    cached_id = str(cached.get("record_id") or "")
                    cached_rec = engine.get_record(cached_id) if cached_id else None
                    if cached_rec and cached_rec.is_active == 1 and cached_rec.clean_status == "active":
                        cache_hit = True
                        any_written = True
                        last_saved_id = cached_rec.id
                        last_saved_file = cached_rec.source_file
                        surviving_window_record_ids.add(cached_rec.id)
                        sum_text = str(cached.get("summary") or cached_rec.summary[:240] or "")
                        if sum_text:
                            prior_summaries.append(sum_text)
                        cache_updates[wkey] = {
                            "sha256": wsha,
                            "retained": True,
                            "record_id": cached_rec.id,
                            "source_file": cached_rec.source_file,
                            "summary": sum_text,
                        }
                else:
                    cache_hit = True
                    cache_updates[wkey] = {"sha256": wsha, "retained": False}
            if cache_hit:
                if is_last_window:
                    status = _commit_cached_final_window(
                        home=home, cfg=cfg, engine=engine, state=state, adapter=adapter,
                        name=name, key=key, path=path, mtime=mtime, unignored_at=unignored_at,
                        workspace=session.workspace, is_multi=is_multi,
                        any_written=any_written, last_saved_id=last_saved_id, last_saved_file=last_saved_file,
                        cache_updates=cache_updates, valid_window_keys=valid_wkeys,
                        surviving_ids=surviving_window_record_ids,
                    )
                    if status in ("failed", "ignored", "skipped"):
                        counts[status] += 1
                        break
                else:
                    state.mark_window_done(
                        key, wkey, mtime=mtime, source_agent=name, source_path=str(path),
                        expected_unignored_at=unignored_at,
                        window_cache_updates=cache_updates,
                        valid_window_keys=valid_wkeys,
                    )
                continue
            if strategy is None:
                strategy = get_strategy(cfg.strategy)
                _set_host_static_rules(strategy, engine, cfg)
            if provider is None:
                provider = provider_override or create_provider(cfg.stage1_provider, memory_home=home)
            win_session = replace(session, turns=win_turns)
            outcome, saved_id, saved_file = _process_session_window(
                home=home, cfg=cfg, engine=engine, state=state, adapter=adapter,
                name=name, key=key, path=path, mtime=mtime, unignored_at=unignored_at,
                win_session=win_session, win_idx=win_idx, total_windows=len(windows),
                wkey=wkey, strategy=strategy, provider=provider,
                prior_written_id=last_saved_id, prior_written_file=last_saved_file,
                any_prior_written=any_written,
                prior_summaries=prior_summaries,
                window_sha=wsha,
                cache_updates=cache_updates,
                valid_window_keys=valid_wkeys,
                surviving_ids=surviving_window_record_ids,
            )
            if outcome in ("written", "window_done"):
                if outcome == "written":
                    counts["written"] += 1
                    any_written = True
                    last_saved_id = saved_id
                    last_saved_file = saved_file
                    if saved_id:
                        surviving_window_record_ids.add(saved_id)
                    if wkey in cache_updates and cache_updates[wkey].get("summary"):
                        prior_summaries.append(str(cache_updates[wkey]["summary"]))
                continue
            if outcome == "committed_noop_after_write":
                break
            if outcome in ("failed", "ignored", "skipped"):
                counts[outcome] += 1
                break
    if counts["processed"] > 0:
        sessions = state.load()["conversations"]
    pending_failures = 0
    for mtime, key, _, _, _ in candidates:
        entry = sessions.get(state._key(sessions, key), {})
        if (not entry.get("ignored") and float(entry.get("scan_failure_mtime") or 0) == mtime and
                float(entry.get("last_extracted_mtime") or 0) < mtime):
            pending_failures += 1
    duration_ms = int(round((time.perf_counter() - t0) * 1000))
    iso_ts = _iso_now()
    out = {
        "status": "partial_failure" if counts["failed"] or pending_failures else "ok",
        **counts,
        "pending_failures": pending_failures,
        "duration_ms": duration_ms,
        "timestamp": iso_ts,
    }
    _record_pipeline_run_summary(
        state,
        "scan",
        out,
        fsync_fallback=bool(counts["processed"] or counts["failed"]),
    )
    return out


def _consolidation_state_stamp(home: Path) -> str:
    cs_path = home / "index" / "consolidation_state.json"
    if not cs_path.is_file():
        return ""
    try:
        return _text_sha256(cs_path.read_text(encoding="utf-8"))
    except OSError:
        return ""


def _compute_changed_groups(old_l1: str, new_l1: str, statuses: dict[str, Any]) -> list[dict[str, Any]]:
    old_map = {g.title.casefold(): g for g in parse_l1_groups(old_l1, statuses) if g.is_active}
    new_list = [g for g in parse_l1_groups(new_l1, statuses) if g.is_active]
    new_keys = {g.title.casefold() for g in new_list}
    changed: list[dict[str, Any]] = []
    for ng in new_list:
        nk = ng.title.casefold()
        after_len = len(clean_group_narrative(ng))
        prior = old_map.get(nk)
        if prior is None:
            changed.append(
                {"title": ng.title, "action": "added", "before_chars": 0, "after_chars": after_len, "delta_chars": after_len}
            )
        else:
            before_len = len(clean_group_narrative(prior))
            if old_l1[prior.start:prior.end] != new_l1[ng.start:ng.end]:
                changed.append(
                    {
                        "title": ng.title,
                        "action": "updated",
                        "before_chars": before_len,
                        "after_chars": after_len,
                        "delta_chars": after_len - before_len,
                    }
                )
    for ok, og in old_map.items():
        if ok not in new_keys:
            before_len = len(clean_group_narrative(og))
            changed.append(
                {
                    "title": og.title,
                    "action": "superseded",
                    "before_chars": before_len,
                    "after_chars": 0,
                    "delta_chars": -before_len,
                }
            )
    return changed


def _validate_patch_in_memory(
    engine: Any,
    patch: Any,
    old_l0: str,
    old_l1: str,
    *,
    allow_shrink: bool,
    allowed_revoked_bullets: set[str],
) -> tuple[str, dict[str, str]]:
    from ..storage.engine import _parse_markdown, _preserve_group_status

    if not allow_shrink:
        metadata, _ = _parse_markdown(old_l1)
        validate_l1_narratives(
            old_l1,
            patch.updated_l1_handbook,
            group_statuses=metadata.get("trimemory_task_groups") or metadata.get("agent_memory_task_groups"),
            revoked_groups=patch.revoked_l1_groups,
        )
    for heading in ("General Tips", "User preferences"):
        if not allow_shrink:
            old_keys = {bullet_key(item) for item in section_rule_blocks(old_l0, heading)}
            new_keys = {bullet_key(item) for item in section_rule_blocks(patch.updated_l0_summary, heading)}
            allowed = {bullet_key(item) for item in allowed_revoked_bullets} | set(patch.rescoping_revoked)
            if old_keys - new_keys - allowed:
                raise SafetyGateError("refusing to remove protected rules from " + heading)

    new_l1 = _preserve_group_status(old_l1, patch.updated_l1_handbook)
    preview_views: dict[str, str] = {"shared": patch.updated_l0_summary}
    for client in ("agy", "codex"):
        proposed = getattr(patch, "updated_l0_" + client)
        if proposed.strip():
            rules = engine._rule_lists(proposed)
        else:
            rules = engine._load_specific(client, old_l0)
            revoked = {bullet_key(item) for item in allowed_revoked_bullets} | set(patch.rescoping_revoked)
            rules = {
                k: [item for item in values if bullet_key(item) not in revoked]
                for k, values in rules.items()
            }
        specific = engine._specific_rules(patch.updated_l0_summary, rules)
        preview_views[client] = engine._compile_view(patch.updated_l0_summary, specific, client=client)
    return new_l1, preview_views


def run_consolidate(
    cfg: Any = None,
    *,
    memory_home: str | Path | None = None,
    if_dirty: Any = _UNSET,
    sync_targets: bool = True,
    allow_shrink: bool = False,
    compact_group: str | None = None,
    dry_run: bool = False,
    max_batches: int = 3,
    config: Any = None,
    provider_override: Any = None,
    max_conflict_retries: int | None = None,
) -> dict[str, Any]:
    from ..providers import create_provider
    from ..rules import resolve_revoked_bullets
    from ..storage import StateManager, StorageEngine
    from ..storage.engine import _parse_markdown
    from ..strategies import get_strategy

    t0 = time.perf_counter()
    passed_cfg = cfg if cfg is not None else config
    home = resolve_memory_home(memory_home or getattr(passed_cfg, "memory_home", None))
    compact_clean = (compact_group or "").strip() or None
    if compact_clean is not None:
        effective_if_dirty = False
    elif if_dirty is not _UNSET:
        effective_if_dirty = bool(if_dirty)
    else:
        effective_if_dirty = False if cfg is not None else True

    batch_limit = 1 if (dry_run or compact_clean is not None or allow_shrink) else max(1, int(max_batches))
    engine = StorageEngine(memory_home=home, read_only=dry_run)
    state = StateManager(memory_home=home, read_only=dry_run)

    def _finish_return(payload: dict[str, Any], *, keep_minimal: bool = False) -> dict[str, Any]:
        dur = int(round((time.perf_counter() - t0) * 1000))
        ts = _iso_now()
        summary_entry = {**payload, "duration_ms": dur, "timestamp": ts}
        if not dry_run:
            _record_pipeline_run_summary(
                state,
                "consolidate",
                summary_entry,
                fsync_fallback=not keep_minimal,
            )
        if keep_minimal:
            return payload
        payload.setdefault("duration_ms", dur)
        payload.setdefault("timestamp", ts)
        return payload

    total_processed = 0
    initial_dirty_count: int | None = None
    changelogs: list[str] = []
    last_applied: dict[str, Any] = {}
    last_synced: list[dict[str, Any]] = []
    compacted_titles: list[str] = []

    try:
        stop_batches = False
        for batch_idx in range(batch_limit):
            conflict_attempt = 0
            while True:
                cons_lock = contextlib.nullcontext() if dry_run else state.lock("consolidate", timeout=10.0)
                with cons_lock:
                    eff_cfg = passed_cfg or load_config(home)
                    recovery = (
                        {"completed": 0, "superseded_count": 0, "deferred": 0, "synced_targets": []}
                        if dry_run
                        else finish_pending_consolidations(engine, state, eff_cfg, sync_targets=sync_targets)
                    )
                    dirty_count = engine.count_dirty_records()
                    if initial_dirty_count is None:
                        initial_dirty_count = dirty_count
                    if batch_idx > 0 and dirty_count == 0:
                        stop_batches = True
                        break
                    if effective_if_dirty and dirty_count == 0:
                        if dry_run:
                            preview_synced = (
                                sync_instruction_targets(
                                    l0_summary=engine.read_l0_summary(),
                                    l0_by_view=engine.read_l0_views(),
                                    targets=eff_cfg.instruction_targets,
                                    memory_home=home,
                                    dry_run=True,
                                    target_views=eff_cfg.target_views,
                                )
                                if sync_targets
                                else []
                            )
                            return _finish_return(
                                {
                                    "status": "dry_run",
                                    "dirty_count": 0,
                                    "processed_count": 0,
                                    "changelog": "",
                                    "l0_diff": "",
                                    "l1_diff": "",
                                    "changed_groups": [],
                                    "synced_targets": preview_synced,
                                }
                            )
                        if recovery["completed"] or recovery["deferred"]:
                            return _finish_return(
                                {
                                    "status": "sync_deferred" if recovery["deferred"] else "recovered_pending",
                                    "dirty_count": 0,
                                    **recovery,
                                }
                            )
                        if sync_targets and state.load().get("instruction_sync_pending"):
                            synced = sync_current_instructions(engine, state, eff_cfg)
                            return _finish_return({"status": "sync_retried", "dirty_count": 0, "synced_targets": synced})
                        return _finish_return({"status": "skipped_clean", "dirty_count": 0}, keep_minimal=True)

                    state_lock = contextlib.nullcontext() if dry_run else state.lock("state")
                    with state_lock:
                        pending = [
                            r
                            for r in _active_records(engine)
                            if r.consolidated_at is None or r.updated_at > r.consolidated_at
                        ]
                        blocked = _check_dirty_privacy(state, engine, pending, eff_cfg, dry_run=dry_run)
                    dirty_count = engine.count_dirty_records()
                    if batch_idx > 0 and dirty_count == 0:
                        stop_batches = True
                        break
                    if effective_if_dirty and dirty_count == 0:
                        if dry_run:
                            return _finish_return(
                                {
                                    "status": "dry_run",
                                    "dirty_count": 0,
                                    "processed_count": 0,
                                    "changelog": "",
                                    "l0_diff": "",
                                    "l1_diff": "",
                                    "changed_groups": [],
                                    "synced_targets": [],
                                }
                            )
                        if sync_targets and state.load().get("instruction_sync_pending"):
                            synced = sync_current_instructions(engine, state, eff_cfg)
                            return _finish_return({"status": "sync_retried", "dirty_count": 0, "synced_targets": synced})
                        return _finish_return({"status": "skipped_clean", "dirty_count": 0}, keep_minimal=True)

                    if compact_clean is not None:
                        # Single-chapter compaction freezes all other L1 chapters; never consume unrelated dirty records.
                        dirty = []
                    else:
                        dirty = engine.get_dirty_records(max_chars=80000, exclude_ids=blocked)
                    if not dirty and blocked and compact_clean is None:
                        if batch_idx > 0 and total_processed > 0:
                            stop_batches = True
                            break
                        return _finish_return({"status": "skipped_unverified", "dirty_count": dirty_count})
                    if batch_idx > 0 and not dirty:
                        stop_batches = True
                        break

                    requests: list[tuple[MemoryRecord, list[str], dict[str, Any]]] = []
                    revoked_rules = []
                    for record in dirty:
                        try:
                            data = json.loads(record.raw_memory)
                        except (TypeError, ValueError):
                            continue
                        if not isinstance(data, dict):
                            continue
                        if record.id.startswith("remember-") and isinstance(data.get("revoked_rules"), list):
                            revoked_rules.extend(item for item in data["revoked_rules"] if isinstance(item, str) and item)
                        raw_slugs = data.get("superseded_slugs")
                        if isinstance(raw_slugs, list):
                            requests.append(
                                (record, [item.strip() for item in raw_slugs if isinstance(item, str) and item.strip()], data)
                            )
                    dirty_ids = [record.id for record in dirty]
                    all_active = _active_records(engine)
                    candidate_targets = [
                        item
                        for item in all_active
                        if item.category in ("rollout", "troubleshooting", "note") and (item.workspace or "").strip()
                    ]
                    adjacency: dict[str, set[str]] = {}
                    for src_rec, slugs, _ in requests:
                        explicit = src_rec.id.startswith("remember-")
                        pool = all_active if explicit else [r for r in candidate_targets if r.updated_at <= src_rec.updated_at]
                        for item in resolve_superseded_records(src_rec, slugs, pool):
                            if not explicit and not (src_rec.workspace.strip() and workspaces_overlap(item.workspace, src_rec.workspace)):
                                continue
                            if (not explicit or item.id in dirty_ids) and src_rec.updated_at < item.updated_at:
                                continue
                            adjacency.setdefault(src_rec.id, set()).add(item.id)

                    def _can_reach(start: str, goal: str) -> bool:
                        seen: set[str] = set()
                        stack = [start]
                        while stack:
                            cur = stack.pop()
                            if cur == goal:
                                return True
                            if cur in seen:
                                continue
                            seen.add(cur)
                            stack.extend(adjacency.get(cur, ()))
                        return False

                    acyclic = {src: {dst for dst in dsts if not _can_reach(dst, src)} for src, dsts in adjacency.items()}
                    explicit_ids = {dst for src, dsts in acyclic.items() if src.startswith("remember-") for dst in dsts}
                    passive_ids = {dst for src, dsts in acyclic.items() if not src.startswith("remember-") for dst in dsts} - explicit_ids
                    active_superseded = [item for item in all_active if item.id in explicit_ids]
                    passive_superseded = [item for item in all_active if item.id in passive_ids]
                    for record, _, data in requests:
                        data["superseded_slugs"] = sorted(acyclic.get(record.id, ()))
                        record.raw_memory = json.dumps(data, ensure_ascii=False)
                    current_l0 = engine.read_l0_summary()
                    current_l1 = engine.read_l1_handbook()
                    current_views = engine.read_l0_views()
                    baseline_l0_sha = _text_sha256(current_l0)
                    baseline_l1_sha = _text_sha256(current_l1)
                    baseline_views_sha = _views_sha256(current_views)
                    baseline_cs_sha = _consolidation_state_stamp(home)
                    baseline_pending_ids = {p["id"] for p in engine.pending_consolidations()}
                    baseline_dirty_versions = {record.id: record.updated_at for record in dirty}
                    baseline_superseded_versions = {
                        item.id: item.updated_at for item in [*active_superseded, *passive_superseded]
                    }
                    provider = provider_override or create_provider(
                        eff_cfg.stage2_provider,
                        memory_home=None if dry_run else home,
                    )
                    strategy = get_strategy(eff_cfg.strategy)
                    _set_host_static_rules(strategy, engine, eff_cfg)
                    set_views = getattr(strategy, "set_l0_views", None)
                    if callable(set_views):
                        set_views(current_views)
                    set_passive = getattr(strategy, "set_passive_superseded", None)
                    if callable(set_passive):
                        set_passive(passive_superseded)

                # Release consolidate lock during slow Stage-2 model call.
                strat_kwargs: dict[str, Any] = {
                    "provider": provider,
                    "dirty_records": dirty,
                    "current_l0_summary": current_l0,
                    "current_l1_handbook": current_l1,
                    "mode": "batch_daily",
                    "superseded_records": active_superseded,
                    "revoked_rules": revoked_rules,
                    "allow_shrink": allow_shrink,
                }
                if compact_clean is not None and "compact_group" in inspect.signature(strategy.run_consolidation).parameters:
                    strat_kwargs["compact_group"] = compact_clean
                patch = strategy.run_consolidation(**strat_kwargs)
                patch.processed_ids = dirty_ids
                superseded_ids = explicit_ids | passive_ids
                allowed_revoked = resolve_revoked_bullets(current_l0, active_superseded, revoked_rules)

                if dry_run:
                    new_l1_preview, preview_views = _validate_patch_in_memory(
                        engine,
                        patch,
                        current_l0,
                        current_l1,
                        allow_shrink=allow_shrink,
                        allowed_revoked_bullets=allowed_revoked,
                    )
                    l1_meta, _ = _parse_markdown(current_l1)
                    statuses = l1_meta.get("trimemory_task_groups") or l1_meta.get("agent_memory_task_groups", {})
                    changed_groups = _compute_changed_groups(
                        current_l1, new_l1_preview, statuses if isinstance(statuses, dict) else {}
                    )
                    l0_diff = "".join(
                        difflib.unified_diff(
                            current_l0.splitlines(keepends=True),
                            patch.updated_l0_summary.splitlines(keepends=True),
                            fromfile="before/summary_shared.md",
                            tofile="after/summary_shared.md",
                        )
                    )
                    l1_diff = "".join(
                        difflib.unified_diff(
                            current_l1.splitlines(keepends=True),
                            new_l1_preview.splitlines(keepends=True),
                            fromfile="before/MEMORY.md",
                            tofile="after/MEMORY.md",
                        )
                    )
                    preview_synced = (
                        sync_instruction_targets(
                            l0_summary=patch.updated_l0_summary,
                            l0_by_view=preview_views,
                            targets=eff_cfg.instruction_targets,
                            memory_home=home,
                            dry_run=True,
                            target_views=eff_cfg.target_views,
                        )
                        if sync_targets
                        else []
                    )
                    return _finish_return(
                        {
                            "status": "dry_run",
                            "dirty_count": dirty_count,
                            "processed_count": len(dirty),
                            "changelog": patch.changelog,
                            "l0_diff": l0_diff,
                            "l1_diff": l1_diff,
                            "changed_groups": changed_groups,
                            "synced_targets": preview_synced,
                        }
                    )

                with state.lock("consolidate", timeout=10.0):
                    with state.lock("state"):
                        if _check_dirty_privacy(state, engine, dirty, eff_cfg):
                            return _finish_return(
                                {
                                    "status": "skipped_privacy_changed",
                                    "dirty_count": engine.count_dirty_records(),
                                    "processed_count": total_processed,
                                }
                            )
                        doc_mutated = (
                            _text_sha256(engine.read_l0_summary()) != baseline_l0_sha
                            or _text_sha256(engine.read_l1_handbook()) != baseline_l1_sha
                            or _views_sha256(engine.read_l0_views()) != baseline_views_sha
                        )
                        cur_pending_ids = {p["id"] for p in engine.pending_consolidations()}
                        pipeline_mutated = (cur_pending_ids != baseline_pending_ids) or (
                            _consolidation_state_stamp(home) != baseline_cs_sha
                        )
                        records_mutated = False
                        for did, prev_updated in baseline_dirty_versions.items():
                            cur = engine.get_record(did)
                            if (
                                cur is None
                                or cur.is_active != 1
                                or cur.clean_status != "active"
                                or not (cur.consolidated_at is None or cur.updated_at > cur.consolidated_at)
                                or cur.updated_at != prev_updated
                            ):
                                records_mutated = True
                                break
                        if not records_mutated:
                            for sid, prev_updated in baseline_superseded_versions.items():
                                cur = engine.get_record(sid)
                                if cur is None or cur.is_active != 1 or cur.updated_at != prev_updated:
                                    records_mutated = True
                                    break
                        mutated = doc_mutated or pipeline_mutated or records_mutated
                        if mutated:
                            if max_conflict_retries is not None:
                                retry_cap = max(0, int(max_conflict_retries))
                            elif provider_override is None or pipeline_mutated or records_mutated:
                                retry_cap = 1
                            else:
                                retry_cap = 0
                            if conflict_attempt < retry_cap:
                                conflict_attempt += 1
                                continue
                            return _finish_return(
                                {
                                    "status": "aborted_concurrent_modification",
                                    "dirty_count": engine.count_dirty_records(),
                                    "processed_count": total_processed,
                                }
                            )
                        applied = engine.apply_consolidation_patch(
                            patch,
                            allow_shrink=allow_shrink,
                            allowed_revoked_bullets=allowed_revoked,
                            pending_superseded_ids=sorted(superseded_ids),
                            pending_sync=sync_targets,
                        )
                    followup = finish_pending_consolidations(engine, state, eff_cfg, sync_targets=sync_targets)
                    last_synced = followup["synced_targets"]
                    last_applied = applied
                    total_processed += len(dirty)
                    if patch.changelog.strip():
                        changelogs.append(patch.changelog.strip())
                    if compact_clean is not None:
                        l1_meta_after, _ = _parse_markdown(engine.read_l1_handbook())
                        statuses_after = l1_meta_after.get("trimemory_task_groups") or l1_meta_after.get("agent_memory_task_groups", {})
                        compacted_titles = [
                            item["title"]
                            for item in _compute_changed_groups(
                                current_l1,
                                engine.read_l1_handbook(),
                                statuses_after if isinstance(statuses_after, dict) else {},
                            )
                            if item["action"] in ("added", "updated")
                        ]
                    break

            if stop_batches or compact_clean is not None or allow_shrink or engine.count_dirty_records() == 0:
                break
    except Exception as exc:
        if not dry_run:
            dur = int(round((time.perf_counter() - t0) * 1000))
            _record_pipeline_run_summary(
                state,
                "consolidate",
                {
                    "status": "error",
                    "error": str(exc)[:320],
                    "error_type": type(exc).__name__,
                    "dirty_count": initial_dirty_count if initial_dirty_count is not None else 0,
                    "processed_count": total_processed,
                    "compact_group": compact_clean or "",
                    "duration_ms": dur,
                    "timestamp": _iso_now(),
                },
                fsync_fallback=True,
            )
        raise

    result_payload: dict[str, Any] = {
        "status": "ok",
        "dirty_count": initial_dirty_count or 0,
        "processed_count": total_processed,
        "changelog": " | ".join(changelogs) if changelogs else "",
        "applied": last_applied,
        "synced_targets": last_synced,
    }
    if compact_clean is not None:
        result_payload["compacted_group"] = compact_clean
        result_payload["replacement_groups"] = compacted_titles
    return _finish_return(result_payload)

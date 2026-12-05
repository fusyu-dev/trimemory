from __future__ import annotations

from dataclasses import replace
import inspect
import os
import time
from pathlib import Path
from typing import Any

from ..config import load_config, resolve_memory_home
from ..models import ProviderError
from .common import (
    _active_records,
    _cleanup_agy_cli_brains_best_effort,
    _ignore_nomem,
    _iso_now,
    _passive_supersede_candidates,
    _record_from_result,
    _record_pipeline_run_summary,
    _record_scan_failure,
    _set_host_static_rules,
)


_NON_PRIVACY_SKIP_EXCLUDED = frozenset({"agy_headless_exec", "internal_recursive"})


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

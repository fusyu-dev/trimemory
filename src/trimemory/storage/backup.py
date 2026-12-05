from __future__ import annotations

import contextlib
import difflib
import json
import re
import shutil
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..sync_targets import prune_sync_backups
from .markdown_io import _index_backup_stamp, _prune_auto_backups, _prune_index_backups


def _engine_mod() -> Any:
    from . import engine
    return engine


class BackupMixin:
    def create_backup(
        self,
        destination: str | Path | None = None,
        *,
        dest_dir: str | Path | None = None,
        label: str = "manual",
        keep_auto: int = 10,
    ) -> dict[str, Any]:
        raw_dest = destination if destination is not None else dest_dir
        is_auto = raw_dest is None
        safe_label = re.sub(r"[^A-Za-z0-9_.-]+", "-", (label or "").strip()).strip(".-")
        prefix = (safe_label + "-") if safe_label and safe_label != "manual" else ""
        dest_path = (
            Path(raw_dest).expanduser().resolve()
            if raw_dest is not None
            else self.memory_home / "backups" / (
                prefix + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
            )
        )
        directories = ("index", "knowledge_base", "rollouts", "notes", "runbooks", "archive", "sync")
        if dest_path == self.memory_home or any(
                dest_path == (self.memory_home / name).resolve() or
                (self.memory_home / name).resolve() in dest_path.parents for name in directories + ("storage",)):
            raise ValueError("backup destination cannot be inside copied data")
        if dest_path.exists() and (not dest_path.is_dir() or any(dest_path.iterdir())):
            raise ValueError("backup destination must be an empty directory")
        existed = dest_path.exists()
        eng = _engine_mod()
        with self.acquire_all_locks():
            _prune_index_backups(self.memory_home / "index/.backups", keep=20)
            prune_sync_backups(self.memory_home / "sync/backups", keep=20)
            dest_path.mkdir(parents=True, exist_ok=True)
            try:
                storage = dest_path / "storage"
                storage.mkdir()
                backup_db_path = storage / "memory.sqlite"
                with contextlib.closing(eng.sqlite3.connect(str(self.db_path), timeout=10.0)) as source:
                    with contextlib.closing(eng.sqlite3.connect(str(backup_db_path), timeout=10.0)) as target:
                        source.backup(target)
                # Slim only the backup copy by dropping rebuildable FTS5 pages and vacuuming.
                with contextlib.closing(
                    eng.sqlite3.connect(str(backup_db_path), timeout=10.0, isolation_level=None)
                ) as slim_conn:
                    slim_conn.execute("PRAGMA journal_mode=DELETE")
                    if slim_conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='memories_fts'"
                    ).fetchone():
                        slim_conn.execute("DELETE FROM memories_fts")
                        slim_conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                        slim_conn.execute("VACUUM")
                    integrity = slim_conn.execute("PRAGMA integrity_check").fetchone()[0]
                    if integrity != "ok":
                        raise sqlite3.DatabaseError("backup integrity check failed: " + str(integrity))
                for name in directories:
                    source = self.memory_home / name
                    if source.exists():
                        def ignore(folder: str, names: list[str]) -> set[str]:
                            return {item for item in names if item.endswith(".lock") or
                                    (Path(folder) == self.memory_home / "sync" and item == "logs")}
                        shutil.copytree(source, dest_path / name, symlinks=True, ignore=ignore)
                config = self.memory_home / "config.json"
                if config.is_file():
                    shutil.copy2(config, dest_path / "config.json")
                for name, target in (("MEMORY.md", "knowledge_base/memory.md"),
                                     ("rollout_summaries", "rollouts"), ("skills", "runbooks")):
                    (dest_path / name).symlink_to(target)
                manifest = {"created_at": datetime.now(timezone.utc).isoformat(),
                            "label": label or "manual",
                            "fts_slimmed": True,
                            "source": str(self.memory_home), "destination": str(dest_path),
                            "database": "storage/memory.sqlite", "integrity_check": integrity,
                            "directories": list(directories)}
                eng._atomic_text(dest_path / "backup_manifest.json", self._rules_json(manifest))
                if is_auto and keep_auto >= 0:
                    _prune_auto_backups(self.memory_home / "backups", keep=keep_auto)
                return manifest
            except Exception:
                if existed:
                    for path in dest_path.iterdir():
                        if path.is_dir() and not path.is_symlink():
                            shutil.rmtree(path)
                        else:
                            path.unlink()
                else:
                    shutil.rmtree(dest_path, ignore_errors=True)
                raise

    def restore_backup(self, backup_dir: str | Path, *, keep_auto: int = 10) -> dict[str, Any]:
        source = Path(backup_dir).expanduser().resolve()
        src_db = source / "storage" / "memory.sqlite"
        if not source.is_dir() or not src_db.is_file():
            raise ValueError("invalid backup directory: missing storage/memory.sqlite")
        owned = ("index", "knowledge_base", "rollouts", "notes", "runbooks", "archive", "storage")
        if source == self.memory_home or any(
                source == (self.memory_home / name).resolve() or
                (self.memory_home / name).resolve() in source.parents for name in owned + ("sync",)):
            raise ValueError("backup source cannot be inside live managed directories")
        eng = _engine_mod()
        with self.acquire_all_locks():
            self.memory_home.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".trimemory-restore-", dir=str(self.memory_home.parent)) as tmp_name:
                stage = Path(tmp_name) / "stage"
                stage.mkdir()
                (stage / "storage").mkdir()
                with contextlib.closing(eng.sqlite3.connect(str(src_db), timeout=10.0)) as s_conn:
                    with contextlib.closing(eng.sqlite3.connect(str(stage / "storage" / "memory.sqlite"), timeout=10.0)) as d_conn:
                        s_conn.backup(d_conn)
                        d_conn.execute("PRAGMA journal_mode=WAL")
                        has_fts = d_conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='memories_fts'"
                        ).fetchone()
                        has_memories = d_conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
                        ).fetchone()
                        if has_fts and has_memories:
                            d_conn.execute("DELETE FROM memories_fts")
                            d_conn.execute(
                                "INSERT INTO memories_fts(id,slug,title,tags,workspace,summary,raw_memory) "
                                "SELECT id,slug,title,tags,workspace,summary,"
                                "CASE WHEN substr(ltrim(raw_memory), 1, 1) = '{' THEN '' ELSE raw_memory END "
                                "FROM memories WHERE is_active=1 AND clean_status='active'"
                            )
                            d_conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                            d_conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('optimize')")
                            d_conn.commit()
                        if d_conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                            raise sqlite3.DatabaseError("backup database failed integrity_check")
                for name in ("index", "knowledge_base", "rollouts", "notes", "runbooks", "archive", "sync"):
                    if (source / name).exists():
                        shutil.copytree(
                            source / name, stage / name, symlinks=True,
                            ignore=lambda folder, names: {n for n in names if n.endswith(".lock") or (Path(folder) == source / "sync" and n == "logs")},
                        )
                    else:
                        (stage / name).mkdir(parents=True, exist_ok=True)
                if (source / "config.json").is_file():
                    shutil.copy2(source / "config.json", stage / "config.json")
                pre_backup = self.memory_home / "backups" / (
                    "pre-restore-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
                )
                pre_backup.mkdir(parents=True, exist_ok=True)
                sync_old = [p for p in (self.memory_home / "sync").iterdir() if not p.name.endswith(".lock") and p.name != "logs"] if (self.memory_home / "sync").is_dir() else []
                sync_new = [p for p in (stage / "sync").iterdir() if not p.name.endswith(".lock") and p.name != "logs"]
                moved_old: list[str] = []
                moved_new: list[str] = []
                try:
                    for name in owned:
                        cur = self.memory_home / name
                        if cur.exists() or cur.is_symlink():
                            eng.os.replace(cur, pre_backup / name)
                            moved_old.append(name)
                        eng.os.replace(stage / name, cur)
                        moved_new.append(name)
                    (pre_backup / "sync").mkdir(parents=True, exist_ok=True)
                    for p in sync_old:
                        rel_name = "sync/" + p.name
                        eng.os.replace(p, pre_backup / rel_name)
                        moved_old.append(rel_name)
                    for p in sync_new:
                        rel_name = "sync/" + p.name
                        eng.os.replace(p, self.memory_home / rel_name)
                        moved_new.append(rel_name)
                    if (stage / "config.json").is_file():
                        cur_cfg = self.memory_home / "config.json"
                        if cur_cfg.exists():
                            eng.os.replace(cur_cfg, pre_backup / "config.json")
                            moved_old.append("config.json")
                        eng.os.replace(stage / "config.json", cur_cfg)
                        moved_new.append("config.json")
                    self.ensure_layout()
                    self._read_only = False
                    self._init_db()
                    with self._connect() as r_conn:
                        if r_conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='memories_fts'"
                        ).fetchone():
                            r_conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                            r_conn.commit()
                    state_data = self._state.load()
                    state_data["instruction_sync_pending"] = True
                    self._state._save_locked(state_data)
                except Exception:
                    for name in reversed(moved_new):
                        eng.os.replace(self.memory_home / name, stage / name)
                    for name in reversed(moved_old):
                        eng.os.replace(pre_backup / name, self.memory_home / name)
                    raise
            if keep_auto >= 0:
                _prune_auto_backups(self.memory_home / "backups", keep=max(1, keep_auto))
            return {"restored_from": str(source), "pre_restore_backup": str(pre_backup), "stats": self.stats()}

    def get_consolidation_history(self, *, limit: int = 20, stamp: str | None = None) -> dict[str, Any]:
        """Return recent consolidation state, `.backups/` timeline, and L0/L1 unified diffs."""
        state_file = self.memory_home / "index/consolidation_state.json"
        consolidation: dict[str, Any] = {}
        if state_file.is_file():
            try:
                loaded = json.loads(state_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    consolidation = loaded
            except (OSError, UnicodeError, ValueError):
                consolidation = {}

        backup_dir = self.memory_home / "index/.backups"
        sets: dict[str, list[Path]] = {}
        if backup_dir.is_dir():
            for entry in backup_dir.iterdir():
                if not entry.is_file():
                    continue
                st = _index_backup_stamp(entry.name)
                if st is not None:
                    sets.setdefault(st, []).append(entry)

        def _stamp_sort_key(item: tuple[str, list[Path]]) -> tuple[int, int, str, int]:
            st, paths = item
            try:
                max_mtime = max(p.stat().st_mtime_ns for p in paths)
            except OSError:
                max_mtime = 0
            if st.isdigit():
                return (1, int(st), st, max_mtime)
            return (0, 0, st, max_mtime)

        ranked = sorted(sets.items(), key=_stamp_sort_key, reverse=True)

        def _pick_l0_bak(paths: list[Path]) -> Path | None:
            by_name = {p.name: p for p in paths}
            for cand_prefix in ("summary_shared.md.", "memory_summary."):
                hit = next((p for name, p in by_name.items() if name.startswith(cand_prefix)), None)
                if hit is not None:
                    return hit
            return None

        def _pick_l1_bak(paths: list[Path]) -> Path | None:
            return next((p for p in paths if p.name.startswith("memory.") and p.name.endswith(".bak.md")), None)

        snapshots: list[dict[str, Any]] = []
        for st, paths in ranked:
            try:
                max_mtime_ns = max(p.stat().st_mtime_ns for p in paths)
            except OSError:
                max_mtime_ns = 0
            if st.isdigit() and len(st) >= 16:
                epoch_sec = int(st) / 1_000_000_000.0
            else:
                epoch_sec = max_mtime_ns / 1_000_000_000.0 if max_mtime_ns else 0.0
            created_iso = (
                datetime.fromtimestamp(epoch_sec, timezone.utc).isoformat()
                if epoch_sec > 0
                else ""
            )
            l0_p = _pick_l0_bak(paths)
            l1_p = _pick_l1_bak(paths)
            snapshots.append({
                "stamp": st,
                "created_at": created_iso,
                "mtime": int(epoch_sec),
                "files": sorted(p.name for p in paths),
                "has_l0": l0_p is not None,
                "has_l1": l1_p is not None,
            })

        target_stamp = (stamp or "").strip() or (snapshots[0]["stamp"] if snapshots else None)
        l0_diff = ""
        l1_diff = ""
        if target_stamp is not None:
            idx = next((i for i, s in enumerate(snapshots) if s["stamp"] == target_stamp), None)
            if idx is None:
                if stamp:
                    raise ValueError("backup snapshot not found: " + str(stamp))
            else:
                cur_paths = ranked[idx][1]
                l0_before_path = _pick_l0_bak(cur_paths)
                l1_before_path = _pick_l1_bak(cur_paths)
                if l0_before_path is not None:
                    before_l0 = l0_before_path.read_text(encoding="utf-8")
                    after_l0_path: Path | None = None
                    for newer_idx in range(idx - 1, -1, -1):
                        cand_p = _pick_l0_bak(ranked[newer_idx][1])
                        if cand_p is not None:
                            after_l0_path = cand_p
                            break
                    after_l0 = (
                        after_l0_path.read_text(encoding="utf-8")
                        if after_l0_path is not None
                        else self.read_l0_summary("shared")
                    )
                    l0_diff = "".join(
                        difflib.unified_diff(
                            before_l0.splitlines(keepends=True),
                            after_l0.splitlines(keepends=True),
                            fromfile=f"a/index/summary_shared.md@{target_stamp}",
                            tofile="b/index/summary_shared.md",
                        )
                    )
                if l1_before_path is not None:
                    before_l1 = l1_before_path.read_text(encoding="utf-8")
                    after_l1_path: Path | None = None
                    for newer_idx in range(idx - 1, -1, -1):
                        cand_p = _pick_l1_bak(ranked[newer_idx][1])
                        if cand_p is not None:
                            after_l1_path = cand_p
                            break
                    after_l1 = (
                        after_l1_path.read_text(encoding="utf-8")
                        if after_l1_path is not None
                        else self.read_l1_handbook()
                    )
                    l1_diff = "".join(
                        difflib.unified_diff(
                            before_l1.splitlines(keepends=True),
                            after_l1.splitlines(keepends=True),
                            fromfile=f"a/knowledge_base/memory.md@{target_stamp}",
                            tofile="b/knowledge_base/memory.md",
                        )
                    )

        return {
            "consolidation": consolidation,
            "snapshots": snapshots[: max(1, int(limit))],
            "selected_stamp": target_stamp,
            "l0_diff": l0_diff,
            "l1_diff": l1_diff,
        }


__all__ = ["BackupMixin"]

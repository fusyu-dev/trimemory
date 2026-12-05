# Legacy Codex Memory Migration Guide

TriMemory includes an optional migration command (`trimemory migrate`) for importing existing local Codex v1/v2 memory stores (`~/.codex/memories/` and `~/.codex/memories_v2/`) into a TriMemory home directory (`~/.trimemory/`).

## 1. Snapshot & Isolation Guarantees

- Connects to source SQLite databases using read-only URI mode (`mode=ro`) and captures WAL-consistent snapshots via SQLite's online `.backup` API, followed by `PRAGMA integrity_check`.
- Source and target directories must be disjoint trees.
- Stages the entire import into a temporary directory and runs **12 dynamic conservation checks** computed directly from the input snapshot before publishing.
- Any failure aborts publication cleanly without replacing the target directory.

## 2. Dynamic Conservation Checks

Results are written to `<target>/index/migration_report.json`:

1. `general_tips`: Ordered union of General Tips across v1/v2 summaries matches target summary and rules JSON.
2. `user_preferences`: Ordered union of User preferences matches target summary and rules JSON.
3. `task_groups`: v1 handbook Task Group count and content match indexed records.
4. `rollout_union`: Target rollout ID set equals the union of v1/v2 `thread_id` values.
5. `raw_memory`: Every non-empty v1/v2 body is preserved; conflicting non-empty v2 bodies are archived in `archive/migration/raw_memory_conflicts.json` without silent loss.
6. `last_usage`: Each record keeps the maximum recall timestamp across v1 and v2.
7. `rollout_files`: Active rollout file byte contents and counts match imported records.
8. `notes`: Active note bytes, files, and DB records match.
9. `runbooks`: Active runbooks and companion helper scripts inside skill directories are preserved verbatim.
10. `archives`: Archived files, clean statuses, and active FTS5 index sets match.
11. `legacy_state`: Optional `--legacy-state-path` opt-outs convert faithfully (empty state if omitted).
12. `compatibility_symlinks`: Compatibility symlinks (`MEMORY.md`, `rollout_summaries`, `skills`, etc.) resolve accurately.

## 3. Usage

```bash
# Dry-run test into an isolated temporary directory first
trimemory --home /tmp/trimemory-migration-test migrate \
  --source-home ~/.codex

# Optional: include legacy session privacy state
trimemory --home ~/.trimemory migrate \
  --source-home ~/.codex \
  --legacy-state-path /path/to/legacy_state.json
```

If the target directory already contains database records, `migrate` refuses by default unless `--force-rebuild` is explicitly passed (replacing targets are preserved under `.migration-backup-*`). Always review `index/migration_report.json` before enabling background scheduling or instruction sync.

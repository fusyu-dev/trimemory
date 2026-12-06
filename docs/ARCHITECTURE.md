# TriMemory Architecture & Implementation Contracts (v2.1.0)

([简体中文版本](./ARCHITECTURE.zh-CN.md))

This document describes the architecture, data layout, pipelines, safety gates, and CLI/MCP interfaces of **TriMemory** (`trimemory`) on macOS.

## 1. Runtime & Data Separation

- **Platform**: macOS (`launchd` scheduling, POSIX `fcntl.flock` locks, Python `>= 3.9` with SQLite FTS5 `trigram`, zero external dependencies).
- **Data Home**: Resolved in order: CLI `--home` > `TRIMEMORY_HOME` > `~/.trimemory/`.
- **TCC-Safe Runtime Deployment**: `install.sh` copies `bin/`, `src/`, `launchd/`, and `skills/` into `~/.local/opt/trimemory` and links `~/.local/bin/trimemory` there so `launchd` jobs avoid macOS `~/Documents` TCC permission blocks. Existing `~/.trimemory/config.json` is preserved; newly created configs use `0600` permissions.

## 2. Core Modules

| Module | Responsibility |
| :--- | :--- |
| `cli.py` / `config.py` | CLI router, path resolution, bilingual `language` setting (`auto`/`en`/`zh`), independent Stage-1/Stage-2 provider configs, ingest, schedule, and sync targets |
| `mcp_server.py` | Standard-library JSON-RPC stdio MCP server exposing 5 tools (`memory_get_context`, `memory_read_group`, `memory_search`, `memory_show`, `memory_save_note`) |
| `adapters/` / `models.py` | Read-only `AGYAdapter` & `CodexAdapter` parsing logs into `CanonicalSession` (with Git worktree root resolution, `/swarm` board summary, AGY user-facing `.md` artifacts, and offline L2 recall detection) |
| `providers/` | Structured LLM drivers (`openai-responses`, `openai-chat`, `codex-cli`, `claude-cli`, `agy-cli`), retry/backoff, and `provider_telemetry.jsonl` logging |
| `strategies/three_tier.py` / `rules.py` | Bilingual extraction & consolidation contracts, JSON Schemas, L0 rule protection, `dedupe_l0_escaped_variants`, section-scoped L1 merging, and `--compact-group` |
| `pipelines/` / `eval_harness.py` | Windowed scan, batch consolidation with baseline conflict checks, active `remember` fast/slow paths, runbook promotion, and isolated sandbox eval |
| `hierarchy.py` | `# Task Group:` parsing, bilingual `## Linked L2 Records` / `## 关联 L2 档案` maintenance, narrative conservation checks, and multi-signal orphan routing |
| `storage/engine.py` / `storage/state.py` | Lockless read-only + locked write storage, SQLite FTS5 weighted search (`bm25` + bilingual synonyms + CJK/symbol fallback + Quorum), L0 3-view compilation, slim online backups, and `fcntl.flock` coordination |
| `sync_targets.py` | Idempotent `<!-- BEGIN TRIMEMORY -->` managed blocks, AGY `@[trimemory_agy](...)` include, and 23,000-byte expanded budget enforcement |
| `output_link_audit.py` | Optional fail-open Antigravity `Stop` hook validating local `file:///...#L...` links outside code blocks/inline code (350 ms budget) |
| `ui/server.py` / `ui/static/` / `launchd_ctl.py` | Loopback `127.0.0.1:18930` REST API + zero-build bilingual EN/ZH workbench (`i18n.js`) + live macOS `launchd` schedule hot-reload |

## 3. Data Directory Layout & L0 Single Source of Truth

```text
~/.trimemory/
├── config.json                         # Providers, language, ingest, schedule, sync targets
├── index/
│   ├── summary_shared.md               # L0 shared base (primary read)
│   ├── memory_summary.md               # Mirror of shared base
│   ├── summary_agy.md                  # Compiled view: shared + agy_only_rules.json
│   ├── summary_codex.md                # Compiled view: shared + codex_only_rules.json
│   ├── agy_only_rules.json             # AGY-only tips & preferences overlay
│   ├── codex_only_rules.json           # Codex-only tips & preferences overlay
│   ├── general_tips.json               # Shared engineering tips
│   ├── user_preferences.json           # Shared user preferences
│   ├── consolidation_state.json        # Latest consolidation timestamp, changelog, IDs
│   └── .backups/                       # Pre-consolidation snapshots (retains latest 20)
├── MEMORY.md -> knowledge_base/memory.md
├── knowledge_base/memory.md            # L1 thematic handbook (# Task Group: sections)
├── rollouts/  notes/  runbooks/        # L2 source Markdown & runbook packages
├── archive/                            # Archived records & migration conflicts
├── storage/memory.sqlite               # memories, memories_fts, pending_consolidations
├── backups/                            # Online slim backups (FTS stripped + VACUUM; retains 10)
└── sync/
    ├── state.json                      # Session watermarks, privacy opt-outs, sync_pending
    ├── *.lock                          # consolidate, state, storage, consolidation locks
    ├── backups/                        # Host target backups before edits (retains 20)
    ├── logs/                           # scan, launchd, UI, provider_telemetry.jsonl
    └── ui.pid                          # Detached Web UI PID, port, and home path
```

## 4. Two-Stage Pipelines & Conservation Gates

### Stage-1: Windowed Scan & Evidence Extraction
- Filters sessions by `mtime`, watermark, privacy opt-out, and `idle_seconds` (default 7200s, max 4 per run).
- Splits long sessions into 50,000-char windows (`{key}@wN`), reusing unchanged window hashes via `scan_window_cache` and passing prior window summaries forward.
- Enforces 4 extraction gates: evidence-backed retention, rule hygiene (no host-rule duplicates; `scope=project` forces empty L0 rules), client decoupling (`source_agent != applicability`), and evidence-based supersession against up to 25 active same-project candidates.
- Exponential backoff distinguishes retryable failures (5–60 min or `Retry-After`) from non-retryable failures (6–24 h).

### Stage-2: Section-Scoped Consolidation & Safety Gates
- Feeds the full active L1 group directory plus only affected sections (and targeted `hygiene_context` for Tier-2 L0 demotion candidates).
- `merge_l1_sections` splices updated sections in place so untouched chapters remain byte-for-byte identical.
- `validate_l1_narratives` blocks emptying non-empty narratives and rejects shrinking narratives `>= 120` chars below 50% without explicit revocation.
- Releases the `consolidate` lock during LLM inference and re-checks the `(l0_sha, l1_sha, views_sha, dirty_versions, superseded_versions)` baseline before committing to prevent concurrent overwrites.
- `--dry-run` previews diffs and runs all gates with zero disk writes; `--compact-group <Title>` compacts or splits a single overloaded chapter while preserving 100% of active L2 links; `--allow-shrink` switches to explicit full-handbook compaction.

### Active `remember` Fast/Slow Path
- Runs Stage-1 normalization first. When `scope=global`, `workspace` is empty, `category` is `preference`/`tip`, and there are rules/revocations/supersessions (with no Stage-2 override), a deterministic fast path merges and syncs without a Stage-2 LLM call; all other cases run `incremental_single` Stage-2.

## 5. LLM Providers & Recursion Guards

All 5 built-in providers can be configured independently for Stage-1 and Stage-2:

| Type | Endpoint / Command | Defaults (`AppConfig`) |
| :--- | :--- | :--- |
| `openai-responses` | `POST <base_url>/responses` (`text.format`) | Stage-1: `gpt-6-luna` · Stage-2: `gpt-6.2-sol` · `https://api.openai.com/v1` · `300s` |
| `openai-chat` | `POST <base_url>/chat/completions` (`response_format`) | `strict_schema: true` · `300s` |
| `codex-cli` | `codex exec --skip-git-repo-check --output-schema ...` | Reuses local Codex login · `600s` |
| `claude-cli` | `claude -p --output-format json --json-schema ...` | Reuses local Claude login · `600s` |
| `agy-cli` | `agy --disable-slash-commands --sandbox --settings ...` | `stream-json` stdin (`>=256B`), full tool deny list, temp brain cleanup · `1800s` |

Every CLI provider injects `TRIMEMORY_INTERNAL=1` (plus `AGY_MEMORY_INTERNAL=1` for `agy-cli`) and prefixes prompts with `#nomem` to guarantee internal calls are never re-ingested.

## 6. Hybrid Search, Governance & MCP

- **Search**: Multi-column weighted FTS5 `trigram` (`bm25` weights `slug=6, title=8, summary=4, tags=2, workspace=1.5, raw=1`, skipping JSON blobs) + parameterized `LIKE` for short CJK/symbol terms + Pass 2 script-boundary/bigram splitting + Pass 3 Quorum fallback + bilingual synonym expansion + bounded recall boost (`1.00–1.15`).
- **Privacy**: Re-checked before Stage-1 writes and Stage-2 publication; `ignore`/`unignore` commits immediately under the short `state` lock and defers draft purging (`purge_deferred: true`) if `consolidate` is busy.
- **MCP (`trimemory mcp`)**: Stdio JSON-RPC server defaulting to `shared` view (hiding client-specific records unless requested); `--read-only` removes `memory_save_note` and disables `recall_count` mutations.

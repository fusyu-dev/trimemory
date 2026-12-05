# TriMemory Repository Engineering Guide

This repository contains the source code, zero-build Web UI assets, agent skills, macOS `launchd` templates, tests, and documentation for **TriMemory** (`trimemory`).

## 1. Repository Boundaries & Runtime Separation

- **macOS Only**: TriMemory targets macOS (`launchd`, POSIX `fcntl.flock`, Python `>= 3.9` with SQLite FTS5 `trigram`).
- **Zero Runtime Dependencies**: Keep `src/trimemory/` strictly on the Python standard library and `src/trimemory/ui/static/` zero-build vanilla HTML/CSS/JS.
- **Data Separation**: Personal memory data lives outside the repository at `~/.trimemory/` (override via CLI `--home` > `TRIMEMORY_HOME` > `~/.trimemory/`). Never commit personal databases, backups, or host-specific configuration into Git.
- **macOS TCC Runtime Deployment**: `./install.sh` copies `bin/`, `src/`, `launchd/`, and `skills/` into `~/.local/opt/trimemory` and links `~/.local/bin/trimemory` there so `launchd` jobs avoid macOS `~/Documents` TCC blocks. After code/skill/hook edits, re-run `./install.sh` to update a local runtime installation.

## 2. Test Isolation & Verification Gate

- Every automated test must inherit from `IsolatedMemoryTestCase` (`tests/_sandbox.py`) or isolate `HOME`, `TRIMEMORY_HOME`, session sources, and instruction sync targets inside `tempfile.TemporaryDirectory()`. Never read or write real `~/.trimemory/`, `~/.gemini/`, or `~/.codex/` paths in tests.
- Every Python module must declare `from __future__ import annotations` and remain compatible with macOS `/usr/bin/python3` (Python 3.9+).
- Verify changes with both system Python and a newer Python (when available), plus JS syntax checks:

```bash
PYTHONPATH=src /usr/bin/python3 -W default -m unittest discover -s tests
PYTHONPATH=src python3 -W default -m unittest discover -s tests
for f in src/trimemory/ui/static/i18n.js src/trimemory/ui/static/js/*.js src/trimemory/ui/static/app.js; do
  node --check "$f"
done
```

## 3. Core Architecture & Invariants

- **Adapters (`src/trimemory/adapters/`)**: Read-only session log parsers (`AGYAdapter`, `CodexAdapter`) returning `CanonicalSession`. No LLM calls or DB writes inside adapters.
- **Providers (`src/trimemory/providers/`)**: Structured LLM transports (`openai-responses`, `openai-chat`, `codex-cli`, `claude-cli`, `agy-cli`). All CLI providers inject `TRIMEMORY_INTERNAL=1` and a leading `#nomem` line to prevent recursive ingestion.
- **Strategy (`src/trimemory/strategies/three_tier.py`)**: Bilingual prompt contracts (`language: auto | en | zh`), JSON Schemas, single-source L0 three-view rules, section-scoped L1 consolidation, narrative conservation gates, and L1→L2 reference maintenance.
- **Storage & Locks (`src/trimemory/storage/`)**: Dual lockless read-only + locked write paths; atomic file replacement (`mkstemp` + `fsync` + `os.replace`); lock order `consolidate` → `state` → `storage` → `consolidation`.
- **Host Sync (`src/trimemory/sync_targets.py`)**: Idempotent `<!-- BEGIN TRIMEMORY -->` / `<!-- END TRIMEMORY -->` managed blocks, AGY `@[trimemory_agy](...)` include, and 23,000-byte expanded budget guard.
- **Web UI (`src/trimemory/ui/`)**: Loopback `127.0.0.1:18930` server with `Host`/`Origin` validation, `409` optimistic locking + disk SHA-256 staleness checks, and full EN/ZH i18n (`i18n.js`).
- **MCP Server (`src/trimemory/mcp_server.py`)**: Standard-library JSON-RPC stdio server defaulting to `shared` view, with optional `--read-only` mode.

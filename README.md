# TriMemory

[English](./README.md) | [简体中文](./README.zh-CN.md)

[![Platform: macOS](https://img.shields.io/badge/platform-macOS-000000?logo=apple)](./README.md#requirements)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-3776AB?logo=python&logoColor=white)](./pyproject.toml)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-0f6b5b)](./pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](./LICENSE)

**TriMemory** is a local-first, three-tier (`L0 / L1 / L2`) plain-text engineering memory system for macOS coding agents (**Antigravity**, **Codex**, **Claude Code**, and any **MCP** client).

Instead of hiding your engineering knowledge inside an opaque cloud vector database, TriMemory distills agent conversations and explicit notes into **human-readable Markdown files + a local SQLite FTS5 index**—with zero third-party runtime dependencies, strict privacy opt-out (`#nomem`), per-client L0 views, a bilingual Web UI workbench, and a native stdio MCP server.

![TriMemory Web UI — L0/L1/L2 Memory Tree](./docs/screenshots/memory-tree.png)

---

## Architecture

```mermaid
flowchart LR
  S["Agent Sessions<br/>(Antigravity · Codex · Manual)"] -->|Stage-1 Scan / Remember| L2["L2 · Raw Records<br/>notes/ · rollouts/ · runbooks/<br/>+ SQLite FTS5"]
  L2 -->|Stage-2 Consolidation<br/>with Safety Gates| L1["L1 · Topic Handbooks<br/>MEMORY.md (# Task Group)"]
  L2 -->|Promote Runbook| RB["L2 · Runbooks<br/>runbooks/&lt;slug&gt;/SKILL.md"]
  L1 -->|Thin Pointers + Rules| L0["L0 · Single-Source Views<br/>summary_shared.md<br/>+ agy/codex overlays"]
  L0 -->|Managed Block Sync<br/>23 KB Budget Guard| H["Host AGENTS.md<br/>Antigravity · Codex"]
  L0 & L1 & L2 -->|Read / Search / Note| MCP["MCP Server (stdio)<br/>+ CLI + Web UI (:18930)"]
```

### Three-Tier Progressive Recall

| Tier | Files | Purpose |
| :--- | :--- | :--- |
| **L0 · Routing & Invariants** | `index/summary_shared.md`, `summary_agy.md`, `summary_codex.md` | Cross-project hard rules, preferences, and thin project routing pointers compiled deterministically from one shared base + per-client JSON overlays. Synced into host `AGENTS.md` managed blocks with a **23,000-byte** expanded budget guard. |
| **L1 · Topic Handbooks** | `MEMORY.md` → `knowledge_base/memory.md` | Project/domain `# Task Group:` chapters updated via section-scoped incremental consolidation (untouched chapters remain byte-for-byte unchanged, protected by narrative conservation gates). |
| **L2 · Raw Details & Runbooks** | `notes/`, `rollouts/`, `runbooks/<slug>/SKILL.md`, `storage/memory.sqlite` | Evidence-backed session rollouts, troubleshooting logs, explicit notes, and reusable runbook packages (with companion scripts preserved). |

---

## Key Features

- **Zero External Dependencies**: Pure Python standard library (`>= 3.9`, compatible with macOS `/usr/bin/python3`) and zero-build vanilla HTML/CSS/JS Web UI.
- **Full-Stack Bilingual (English & Simplified Chinese)**:
  - Bilingual Web UI with instant `EN / 中` toggle.
  - Configurable `language` (`auto` / `en` / `zh`) controlling Stage-1 extraction and Stage-2 consolidation output language.
  - Bilingual technical synonym expansion and hybrid FTS5 `trigram` + short-token `LIKE` + Quorum search (handles 2-char CJK words and symbols like `C++`).
- **5 Built-In LLM Providers (Decoupled Stage-1 & Stage-2)**:
  - `openai-responses` (`/v1/responses`)
  - `openai-chat` (`/v1/chat/completions`)
  - `codex-cli` (`codex exec`)
  - `claude-cli` (`claude -p`)
  - `agy-cli` (`agy` via `stream-json` stdin & tool isolation)
- **Strict Privacy & Recursion Guards**:
  - Inline `#nomem` marker (ignoring code fences/inline code) or `trimemory ignore` immediately excludes a session and purges uncommitted drafts.
  - Re-verifies privacy state prior to Stage-1 writes and Stage-2 publication; injects `TRIMEMORY_INTERNAL=1` + `#nomem` into all CLI provider calls to prevent recursive ingestion.
- **Deterministic Offline Governance**:
  - `trimemory audit [--fix]` checks and repairs dangling L0→L1→L2 links, attaches corroborated orphans, flags near-duplicate L0 rules, bloated L1 sections (`> 4,000` chars), stale host paths, and 30-day cold records—with zero LLM calls.
  - `trimemory eval --mode search` benchmarks local FTS5 Recall@K / MRR; `trimemory eval` runs offline consolidation replay in an isolated sandbox.
- **Multi-Agent Memory Importer (CLI + Visual Web UI)**:
  - Auto-detects and parses existing local memory/rule documents from **Claude Code** (`~/.claude/projects/*/memory/*.md`, `CLAUDE.md`, `.claude/rules/`), **Codex**, **Windsurf**, **Cursor** (`.cursor/rules/*.mdc`, `.cursorrules`), **Cline / Roo Code** (`Rules`, `memory-bank/`), **OpenCode / Gemini CLI / Copilot**, and generic Markdown/project folders.
  - Supports pasting exported memories/JSON or dragging and dropping `.md` / `.mdc` / `.txt` / `.json` files from **ChatGPT**, **Claude Web**, **Gemini App**, or any other agent—with automatic secret redaction, idempotent deduplication, dry-run preview, per-item metadata editing, and automatic pre-import backups.
- **Local Web UI & Stdio MCP Server**:
  - `trimemory ui --detach` serves a loopback-only (`127.0.0.1:18930`) workbench with L0/L1/L2 tree inspector, multi-view rule editor, 23 KB capacity meters, snapshot diff drawer, dry-run previews, audit workbench, visual multi-agent **Import Memories** panel, visual **Stage-1/Stage-2 Model Providers** panel (with zero-token CLI/HTTP connectivity tests), and macOS `launchd` schedule editor.
  - `trimemory mcp [--read-only]` exposes 5 standard MCP tools (`memory_get_context`, `memory_read_group`, `memory_search`, `memory_show`, `memory_save_note`).

---

## Web UI Screenshots

> Launch the local bilingual workbench anytime with `trimemory ui --detach` (`http://127.0.0.1:18930/`, instant `EN / 中` toggle).

### Core Rules (`L0`) & 23 KB Budget Meters
Single-source rule editing across Shared Base + client-specific overlays (`AGY` / `Codex`), with live `AGENTS.md` sync targets and expanded byte-budget meters.

![Core Rules (L0) & 23 KB Budget Meters](./docs/screenshots/core-rules.png)

### Stage-1 / Stage-2 Model Providers & Health Audit
Configure decoupled HTTP API or local CLI drivers independently for Stage-1 extraction and Stage-2 consolidation, test connectivity with zero token spend, and inspect zero-LLM link integrity and high-recall runbook candidates.

![Stage-1 / Stage-2 Model Providers & Health Audit](./docs/screenshots/model-providers.png)

### Multi-Agent Memory Importer
Auto-detect local rules and memory files from Claude Code, Codex, Windsurf, Cursor, Cline / Roo Code, and OpenCode / Gemini CLI—or paste and drop exported files with automatic secret redaction and dry-run preview.

![Multi-Agent Memory Importer](./docs/screenshots/import-memories.png)

---

## Requirements

- **macOS** (uses `launchd` for optional background scheduling and POSIX `fcntl.flock` for concurrency locks).
- **Python 3.9+** with SQLite **FTS5 `trigram`** support (included in macOS `/usr/bin/python3` and Homebrew Python).
- An LLM backend for Stage-1/Stage-2 extraction & consolidation (OpenAI API / compatible endpoint, or local `codex`, `claude`, or `agy` CLI). Read-only search, `note`, `audit`, `mcp`, and the Web UI work completely offline without any LLM.

---

## Quick Start

### 1. Install on macOS

```bash
git clone https://github.com/fusyu-dev/trimemory.git
cd trimemory

# Preview installation plan (no files modified)
./install.sh --dry-run

# Install runtime to ~/.local/opt/trimemory (avoids macOS ~/Documents TCC blocks)
# and link CLI to ~/.local/bin/trimemory
./install.sh
```

> You can also install via `pipx install .` or `pip install -e .` using [`pyproject.toml`](./pyproject.toml). Using `./install.sh` additionally copies runtime files outside `~/Documents` so macOS `launchd` agents never hit TCC permission errors, and syncs Agent Skills into existing `~/.gemini/config` / `~/.codex` directories.

Make sure `~/.local/bin` is on your `PATH`:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

### 2. Configure Your LLM Provider

`install.sh` creates `~/.trimemory/config.json` (permissions `0600`) if it does not already exist. You can edit providers either visually in the Web UI (**Schedule & Privacy → Model Providers**, with presets and zero-token CLI/HTTP connectivity probes) or directly in `config.json`. See [`config.example.json`](./config.example.json) for all 5 provider templates:

| Provider `type` | Transport | Example `model` | Auth |
| :--- | :--- | :--- | :--- |
| `openai-responses` | `POST /v1/responses` | `gpt-6-luna` / `gpt-6.2-sol` | `OPENAI_API_KEY` (or `api_key_env`) |
| `openai-chat` | `POST /v1/chat/completions` | `gpt-6-luna` / `gpt-6.2-sol` | `OPENAI_API_KEY` (or `api_key_env`) |
| `codex-cli` | `codex exec` | `gpt-6.2-sol` | Local Codex CLI login |
| `claude-cli` | `claude -p` | `claude-sonnet-5-5` / `claude-opus-5-5` | Local Claude CLI login |
| `agy-cli` | `agy` (`stream-json`) | `gemini-4-hydrogen-medium` / `gemini-4-neon-medium` | Local Antigravity CLI login |

Set `"language"` in `~/.trimemory/config.json` to `"auto"` (default: mirror input session language), `"en"`, or `"zh"`.

### 3. Try It Out

```bash
# Save an explicit note (zero LLM calls, immediately searchable)
trimemory note --title "SQLite WAL backup" --body "Use sqlite3 online .backup API instead of copying .db files directly."

# Remember a rule or preference immediately (Stage-1 + fast-path merge + sync)
trimemory remember --instruction "Always run tests in an isolated temp directory."

# Search across Markdown files and SQLite-only records
trimemory search "SQLite backup" --limit 8

# Detect and import memories from other local agents or pasted exports
trimemory import --detect
trimemory import --from claude_code --dry-run
trimemory import --from auto --consolidate
pbpaste | trimemory import --from chatgpt --stdin --dry-run

# Inspect a record with progressive slicing
trimemory show "<id-or-slug>" --outline

# Launch the bilingual Web UI at http://127.0.0.1:18930/
trimemory ui --detach
```

### 4. Optional: Enable macOS Background Scheduling & Host Sync

```bash
# Preview host AGENTS.md managed-block injection
trimemory sync-instructions --dry-run
trimemory sync-instructions

# Enable macOS launchd agents (30m scan + daily 04:00 consolidation)
./install.sh --enable-launchd

# Optional: keep the Web UI running in the background via launchd
./install.sh --enable-ui-launchd
```

### 5. Optional: Connect via MCP

Configure any stdio-capable MCP client (Claude Desktop, Gemini App bridge, Cursor, etc.):

```json
{
  "mcpServers": {
    "trimemory": {
      "command": "/Users/<your-username>/.local/bin/trimemory",
      "args": ["mcp"]
    }
  }
}
```

Use `["mcp", "--read-only"]` for strict read-only access (hides `memory_save_note` and disables `recall_count` writes).

---

## CLI Reference

| Command | Description |
| :--- | :--- |
| `trimemory remember --instruction TEXT` | Immediately extract, merge, and sync an explicit preference, tip, or fact |
| `trimemory note --title T --body B` | Save a quick L2 note (zero LLM calls; consolidated on next cycle) |
| `trimemory search QUERY [--for-agent agy\|codex\|shared]` | Hybrid FTS5 + CJK/symbol search with compact match anchors |
| `trimemory show ID_OR_SLUG [--outline\|--section\|--lines\|--around]` | Read an L2 record with progressive slicing |
| `trimemory scan [--agent all\|agy\|codex] [--quiet-noop]` | Extract reusable findings from idle conversations into L2 |
| `trimemory consolidate [--if-dirty] [--dry-run] [--compact-group TITLE]` | Merge dirty L2 records into L1/L0 or compact/split an overloaded group |
| `trimemory promote ID_OR_SLUG... [--supersede-sources] [--dry-run]` | Distill frequently-recalled L2 records into `runbooks/<slug>/SKILL.md` |
| `trimemory sync-instructions [--dry-run]` | Sync L0 views into `<!-- BEGIN TRIMEMORY -->` managed blocks |
| `trimemory audit [--fix] [--include-unscoped] [--purge-noise] [--archive-cold]` | Zero-LLM link, orphan, near-duplicate, and cold-record governance |
| `trimemory eval [--mode search\|consolidation\|all]` | Offline search Recall/MRR benchmark or sandboxed consolidation replay |
| `trimemory ignore / unignore --session ID` | Exclude or restore a session for privacy |
| `trimemory ui [--port 18930] [--detach] [--no-open] [--stop]` | Manage the local bilingual Web UI workbench |
| `trimemory mcp [--read-only] [--default-view shared\|agy\|codex]` | Run the JSON-RPC stdio MCP server |
| `trimemory reindex / backup / restore --from PATH / status` | Index coordination, slim online backups, restoration, and health status |

---

## Documentation

- [Architecture & Contracts (EN)](./docs/ARCHITECTURE.md) | [架构与实现契约 (中文)](./docs/ARCHITECTURE.zh-CN.md)
- [Design Decisions (EN)](./docs/DESIGN.md) | [设计取舍说明 (中文)](./docs/DESIGN.zh-CN.md)
- [Legacy Codex Memory Migration](./docs/MIGRATION.md)
- [Agent Skill (EN)](./skills/trimemory/SKILL.md) | [Agent Skill (中文)](./skills/trimemory/SKILL.zh-CN.md)
- [Contributing](./CONTRIBUTING.md) · [Security Policy](./SECURITY.md)

## License

Released under the [MIT License](./LICENSE). Copyright (c) 2026 `fusyu-dev`.

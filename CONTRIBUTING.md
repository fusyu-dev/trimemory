# Contributing to TriMemory

Thank you for your interest in contributing to **TriMemory**!

## Core Engineering Principles

1. **macOS-First, Zero Runtime Dependencies**: Keep the Python backend strictly on the Python standard library (`>= 3.9`, compatible with macOS `/usr/bin/python3`) and the Web UI zero-build vanilla HTML/CSS/JS.
2. **Python 3.9 Compatibility**: Every Python module must declare `from __future__ import annotations` and pass the repository's Python 3.9 AST compatibility gate.
3. **Strict Test Sandbox Isolation**: Automated tests must inherit from `IsolatedMemoryTestCase` (`tests/_sandbox.py`) or explicitly isolate `HOME`, `TRIMEMORY_HOME`, session sources, and instruction sync targets inside a `tempfile.TemporaryDirectory()`. Never touch `~/.trimemory/`, `~/.gemini/`, or `~/.codex/` in tests.
4. **Plain-Text Transparency & Conservation**: Never silently drop user rules or L1→L2 links during consolidation; preserve atomic writes (`mkstemp` + `fsync` + `os.replace`) and lock ordering (`consolidate` → `state` → `storage` → `consolidation`).
5. **Bilingual Parity**: Keep user-facing Web UI strings (`src/trimemory/ui/static/i18n.js` + `app.js`) and top-level docs synchronized in both English and Simplified Chinese.

## Running Tests

```bash
# macOS system Python (3.9+)
PYTHONPATH=src /usr/bin/python3 -W default -m unittest discover -s tests

# Homebrew / newer Python (if installed)
PYTHONPATH=src python3 -W default -m unittest discover -s tests

# Web UI JS syntax check
for f in src/trimemory/ui/static/i18n.js src/trimemory/ui/static/js/*.js src/trimemory/ui/static/app.js; do
  node --check "$f"
done
```

## Architecture Overview

- `src/trimemory/adapters/`: Read-only session log adapters (`AGYAdapter`, `CodexAdapter`).
- `src/trimemory/providers/`: LLM transport drivers (`openai-responses`, `openai-chat`, `codex-cli`, `claude-cli`, `agy-cli`).
- `src/trimemory/strategies/`: Extraction/consolidation prompt contracts & safety gates (`ThreeTierStrategy`).
- `src/trimemory/pipelines/`: Passive scan, batch consolidation, active `remember`, and runbook promotion.
- `src/trimemory/storage/`: Markdown + SQLite FTS5 hybrid storage, L0 3-view compilation, backups, and locks.
- `src/trimemory/ui/`: Loopback REST API + zero-build bilingual workbench.
- `src/trimemory/mcp_server.py`: Standard-library JSON-RPC stdio MCP server.

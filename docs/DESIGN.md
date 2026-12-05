# TriMemory Design Decisions

([简体中文版本](./DESIGN.zh-CN.md))

This note explains the key architectural trade-offs behind **TriMemory**.

## 1. Plain-Text Markdown + SQLite Over Vector Databases

- **Inspectable & Editable**: Every preference, engineering rule, topic handbook, and runbook lives in ordinary Markdown under `~/.trimemory/`. You can audit diffs, grep files directly, or recover with plain filesystem tools.
- **Zero External Services**: SQLite FTS5 `trigram` + short-token `LIKE` + bilingual technical synonyms + Quorum fallback delivers fast local lexical retrieval (including 2-character CJK words and code symbols like `C++`) with zero embedding API costs, zero daemon memory overhead, and Python standard library only.

## 2. Three Tiers (`L0 / L1 / L2`) Instead of Flat Memory Injection

- **L0 stays thin**: Coding agents have strict prompt/rule-file size limits (e.g. 24 KB per rule file). Keeping L0 strictly to cross-project invariants and thin routing pointers prevents context bloat and truncation.
- **L1 absorbs project complexity**: Project-specific mechanisms, caveats, and troubleshooting anchor points consolidate into `# Task Group:` sections inside `MEMORY.md`, loaded on demand via `grep -n "^# Task Group:"` or MCP `memory_read_group`.
- **L2 preserves raw evidence**: Detailed rollouts, scripts, and runbook packages live in `notes/`, `rollouts/`, and `runbooks/`, linked from L1 and searchable via `trimemory search` / `trimemory show` progressive slices.

## 3. Single-Source L0 Compilation for Cross-Agent Views

Maintaining separate L0 files for Antigravity, Codex, and MCP clients inevitably causes drift. TriMemory instead treats `index/summary_shared.md` as the single shared base and deterministically overlays `index/agy_only_rules.json` and `index/codex_only_rules.json` to emit `summary_agy.md` and `summary_codex.md`. Source client (`source_agent`) is strictly decoupled from rule scope (`applicability`).

## 4. Section-Scoped Consolidation & Conservation Gates

Asking an LLM to rewrite an entire multi-project handbook on every batch risks silent omissions and prose drift. TriMemory passes only the full directory index plus affected chapters, splices changes back in place (`merge_l1_sections`), and enforces deterministic narrative-length and rule-conservation gates before writing. Heavy compaction or splitting is isolated to explicit `--compact-group` or `--allow-shrink` modes.

## 5. Decoupled Locks & macOS TCC Runtime Isolation

- LLM inference happens *outside* the `consolidate` lock; baseline SHA-256 and record version checks run before committing so interactive `ignore` or Web UI edits never stall on long-running LLM calls and never get silently overwritten.
- `install.sh` deploys runtime code to `~/.local/opt/trimemory` rather than executing directly out of `~/Documents`, avoiding macOS TCC `Operation not permitted` failures under `launchd`.

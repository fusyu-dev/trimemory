---
name: trimemory
description: >-
  Manage local three-tier memory (`~/.trimemory/`, CLI `~/.local/bin/trimemory`).
  Activate only when: (1) the user asks to remember, update, correct, or revoke a preference, rule, or fact (`remember` / `note`);
  (2) the user asks in natural language to exclude or restore a conversation (`ignore` / `unignore`; inline `#nomem` is handled automatically);
  (3) the user asks to open or configure the Web UI or schedule (`ui`);
  (4) the user requests memory audits, link/orphan repairs (`audit [--fix]`), backups/restores (`backup` / `restore`), manual scans, or consolidation (`scan` / `consolidate`).
  Routine read-only L0→L1→L2 recall follows the global `AGENTS.md` `<trimemory>` block directly without loading this skill.
---

# TriMemory: Progressive Recall & Active Operations Guide

([中文版指南](./SKILL.zh-CN.md))

Cross-project invariants and the `What's in Memory` routing map are loaded in the global `AGENTS.md` managed block (`<!-- BEGIN TRIMEMORY -->`). Use this skill for active writes/revocations, privacy controls, Web UI operations, audits, backups, or when operating outside a host with a managed `AGENTS.md` block.

## 1. Progressive Three-Tier Recall (L0 → L1 → L2)

Root directory: `~/.trimemory` (override via `TRIMEMORY_HOME`; CLI: `~/.local/bin/trimemory`)

1. **Tier 1 · L0 Routing (`index/summary_agy.md` · `index/summary_codex.md` · `index/summary_shared.md`)**
   - Pick the matching client view: `summary_agy.md` for Antigravity, `summary_codex.md` for Codex, `summary_shared.md` for other clients.
   - Check whether the current task matches a project or domain in `## What's in Memory`.

2. **Tier 2 · L1 Topic Handbooks (`~/.trimemory/MEMORY.md` → `knowledge_base/memory.md`)**
   - Locate section bounds with `grep -n "^# Task Group:" ~/.trimemory/MEMORY.md` and read only the matching line range (check the `[applicability]` tag).
   - If L0/L1 does not directly cover the topic, fall back to `~/.local/bin/trimemory search "<query>" --for-agent <agy|codex|shared>`.

3. **Tier 3 · L2 Raw Details (`runbooks/` · `notes/` · `rollouts/` · SQLite)**
   - Read files listed under `## Linked L2 Records` / `## 关联 L2 档案`.
   - For SQLite-only records (not materialized as standalone `.md` files), use `trimemory show "<id-or-slug>"`.

## 2. Search & Progressive Reading Commands

```bash
~/.local/bin/trimemory search "<query>" --for-agent agy --limit 8
~/.local/bin/trimemory search "<query>" --workspace "<project-abs-path>" --for-agent agy --limit 8
~/.local/bin/trimemory show "<record-id-or-slug>" --outline
~/.local/bin/trimemory show "<record-id-or-slug>" --section "<heading>"
~/.local/bin/trimemory show "<record-id-or-slug>" --lines 1:80
~/.local/bin/trimemory show "<record-id-or-slug>" --around "<keyword>" -C 6
~/.local/bin/trimemory show "<record-id-or-slug>"
grep -rn -i "<query>" ~/.trimemory/MEMORY.md ~/.trimemory/rollouts ~/.trimemory/notes ~/.trimemory/runbooks
```

Choose `--for-agent agy`, `--for-agent codex`, or `--for-agent shared` according to the active client (`shared` excludes both `agy_only` and `codex_only`).

## 3. Active Remember & Quick Notes

When the user explicitly asks to remember, update, correct, or forget a rule, preference, or fact immediately:

```bash
~/.local/bin/trimemory remember \
  --instruction "<accurate summary of what to remember, update, or revoke>" \
  --workspace "<current workspace path, or omit for global>" \
  --agent agy \
  --json
```

Replace `--agent agy` with `codex`, `claude`, or `manual` as appropriate.

To save a deferred L2 note without running Stage-2 consolidation immediately:

```bash
~/.local/bin/trimemory note \
  --title "<short title>" \
  --body "<Markdown content>" \
  --category note \
  --workspace "<current workspace path>"
```

## 4. Privacy Opt-Out (`#nomem` / `ignore` / `unignore`)

- Inline `#nomem` (outside code fences/inline code) automatically excludes the session during background scans.
- Explicit exclusion or restoration:

```bash
~/.local/bin/trimemory ignore --session "<conversation-id>" --agent agy --json
~/.local/bin/trimemory unignore --session "<conversation-id>" --agent agy --json
```

## 5. Local Web UI (`http://127.0.0.1:18930/`)

```bash
~/.local/bin/trimemory ui --detach          # Start or reuse and open in browser
~/.local/bin/trimemory ui --detach --no-open # Start silently in background
~/.local/bin/trimemory ui --stop            # Stop detached server
```

Supports live `EN / 中文` switching, L0/L1/L2 tree browsing, multi-view rule editing, 23 KB sync budget monitoring, snapshot diff inspection, dry-run governance previews, visual multi-agent memory import (local auto-detect + exported text/Markdown dropzone), Stage-1/Stage-2 model provider configuration (`agy-cli`, `codex-cli`, `claude-cli`, `openai-responses`, `openai-chat` with zero-token connectivity probes), memory language selection (`auto` / `en` / `zh`), and macOS `launchd` schedule hot-reload.

## 6. Maintenance & Governance Commands

```bash
~/.local/bin/trimemory status
~/.local/bin/trimemory import --detect
~/.local/bin/trimemory import --from auto --dry-run
~/.local/bin/trimemory import --from markdown --path "<dir-or-file>" [--consolidate]
~/.local/bin/trimemory audit
~/.local/bin/trimemory audit --fix --include-unscoped
~/.local/bin/trimemory audit --purge-noise --prune-state --archive-cold --dry-run
~/.local/bin/trimemory promote <id-or-slug> [--supersede-sources] [--dry-run]
~/.local/bin/trimemory backup
~/.local/bin/trimemory restore --from "<backup-dir>"
~/.local/bin/trimemory scan --agent all
~/.local/bin/trimemory consolidate --if-dirty
~/.local/bin/trimemory consolidate --dry-run
~/.local/bin/trimemory consolidate --compact-group "<Task Group Title>"
~/.local/bin/trimemory eval --mode search --top-k 5
```

## 7. Guardrails

- Never hand-edit `storage/memory.sqlite`; use `trimemory remember`, `trimemory note`, or `trimemory ui`.
- Always isolate automated tests inside a temporary `TRIMEMORY_HOME` sandbox.
- Only use `consolidate --allow-shrink` when full handbook compaction is explicitly authorized and backed up.

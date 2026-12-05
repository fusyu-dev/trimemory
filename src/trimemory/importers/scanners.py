from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any, Callable

from ..config import load_config
from .parsers import (
    _decode_claude_project_dir,
    _is_pure_markdown_index,
    _make_item,
    _parse_markdown_file_item,
    _parse_yaml_frontmatter,
    _safe_read_text,
    _split_markdown_by_headings,
    parse_exported_text,
)
from .specs import (
    ImportItem,
    MAX_SCAN_FILES,
    _ALLOWED_HIDDEN_RULE_DIRS,
    _ALLOWED_HIDDEN_RULE_FILES,
    _SENSITIVE_DIR_NAMES,
    _SKIP_DIR_NAMES,
    _TEXT_EXTS,
    _strip_managed_blocks,
)


def _is_inside_dir(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def _infer_repo_workspace(path: Path) -> str:
    cur = path if path.is_dir() else path.parent
    for cand in (cur, *cur.parents):
        if (cand / ".git").exists():
            return str(cand.resolve())
        if len(cand.parts) <= 2:
            break
    return str(cur.resolve()) if cur.is_dir() else ""


def _sync_target_paths(home: Path) -> set[Path]:
    try:
        cfg = load_config(home)
        return {Path(p).expanduser().resolve() for p in (cfg.instruction_targets or []) if str(p).strip()}
    except Exception:
        return set()


def _append_markdown_item(
    items: list[ImportItem],
    warnings: list[str],
    detected_paths: list[str],
    file_path: Path,
    **parse_kwargs: Any,
) -> ImportItem | None:
    it, warn = _parse_markdown_file_item(file_path, **parse_kwargs)
    if warn:
        warnings.append(warn)
    if it:
        items.append(it)
        detected_paths.append(str(file_path))
    return it


def _scan_claude_code(
    *,
    user_home: Path,
    custom_path: Path | None,
    default_category: str,
    default_workspace: str,
    default_applicability: str,
    extra_tags: list[str],
) -> tuple[list[ImportItem], list[str], list[str]]:
    items: list[ImportItem] = []
    warnings: list[str] = []
    detected_paths: list[str] = []

    if custom_path is not None:
        base = custom_path.expanduser().resolve()
        if base.is_file():
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                base,
                source_id="claude_code",
                root=base.parent,
                default_category=default_category or "note",
                workspace=default_workspace or _infer_repo_workspace(base),
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
            return items, warnings, detected_paths

        if not base.is_dir():
            warnings.append(f"path not found: {base}")
            return items, warnings, detected_paths

        ws = default_workspace or _infer_repo_workspace(base)
        candidates: list[tuple[Path, str]] = []
        for name in ("CLAUDE.md", "CLAUDE.local.md"):
            fp = base / name
            if fp.is_file():
                candidates.append((fp, default_category or "tip"))
        if (base / ".claude" / "CLAUDE.md").is_file():
            candidates.append((base / ".claude" / "CLAUDE.md", default_category or "tip"))
        for rule_dir in (base / ".claude" / "rules", base / "memory"):
            if rule_dir.is_dir():
                for fp in sorted(rule_dir.rglob("*.md")):
                    if fp.is_file():
                        candidates.append((fp, default_category or ("tip" if rule_dir.name == "rules" else "note")))
        # Also handle pointing directly at ~/.claude or ~/.claude/projects/<x>/memory
        if (base / "projects").is_dir():
            for mem_dir in sorted((base / "projects").glob("*/memory")):
                if mem_dir.is_dir():
                    proj_ws = _decode_claude_project_dir(mem_dir.parent.name)
                    siblings = {p.name for p in mem_dir.glob("*.md") if p.name.upper() != "MEMORY.MD"}
                    for fp in sorted(mem_dir.glob("*.md")):
                        if fp.name.upper() == "MEMORY.MD":
                            raw_t, _ = _safe_read_text(fp, root=mem_dir)
                            if raw_t and _is_pure_markdown_index(raw_t, siblings):
                                continue
                        _append_markdown_item(
                            items,
                            warnings,
                            detected_paths,
                            fp,
                            source_id="claude_code",
                            root=base,
                            default_category=default_category or "note",
                            workspace=default_workspace or proj_ws,
                            applicability=default_applicability,
                            extra_tags=extra_tags,
                        )
        if not candidates and not items:
            # Direct folder of claude memory .md files
            siblings = {p.name for p in base.glob("*.md") if p.name.upper() != "MEMORY.MD"}
            for fp in sorted(base.glob("*.md")):
                if fp.name.upper() == "MEMORY.MD":
                    raw_t, _ = _safe_read_text(fp, root=base)
                    if raw_t and _is_pure_markdown_index(raw_t, siblings):
                        continue
                candidates.append((fp, default_category or "note"))
        for fp, cat in candidates:
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                fp,
                source_id="claude_code",
                root=base,
                default_category=cat,
                workspace=ws,
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
        return items, warnings, detected_paths

    claude_root = user_home / ".claude"
    if not claude_root.is_dir():
        return items, warnings, detected_paths

    # 1. ~/.claude/projects/*/memory/*.md
    projects_dir = claude_root / "projects"
    if projects_dir.is_dir():
        for mem_dir in sorted(projects_dir.glob("*/memory")):
            if not mem_dir.is_dir():
                continue
            proj_ws = _decode_claude_project_dir(mem_dir.parent.name)
            siblings = {p.name for p in mem_dir.glob("*.md") if p.name.upper() != "MEMORY.MD"}
            for fp in sorted(mem_dir.glob("*.md")):
                if fp.name.upper() == "MEMORY.MD":
                    raw_t, _ = _safe_read_text(fp, root=mem_dir)
                    if raw_t and _is_pure_markdown_index(raw_t, siblings):
                        continue
                _append_markdown_item(
                    items,
                    warnings,
                    detected_paths,
                    fp,
                    source_id="claude_code",
                    root=claude_root,
                    default_category=default_category or "note",
                    workspace=default_workspace or proj_ws,
                    applicability=default_applicability,
                    extra_tags=extra_tags,
                )

    # 2. ~/.claude/CLAUDE.md and ~/.claude/rules/*.md
    global_claude = claude_root / "CLAUDE.md"
    if global_claude.is_file():
        _append_markdown_item(
            items,
            warnings,
            detected_paths,
            global_claude,
            source_id="claude_code",
            root=claude_root,
            default_category=default_category or "tip",
            workspace=default_workspace,
            applicability=default_applicability,
            extra_tags=[*extra_tags, "claude-global"],
        )

    rules_dir = claude_root / "rules"
    if rules_dir.is_dir():
        for fp in sorted(rules_dir.rglob("*.md")):
            if not fp.is_file():
                continue
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                fp,
                source_id="claude_code",
                root=claude_root,
                default_category=default_category or "tip",
                workspace=default_workspace,
                applicability=default_applicability,
                extra_tags=[*extra_tags, "claude-rule"],
            )

    return items, warnings, detected_paths


def _scan_codex(
    *,
    user_home: Path,
    custom_path: Path | None,
    sync_targets: set[Path],
    default_category: str,
    default_workspace: str,
    default_applicability: str,
    extra_tags: list[str],
) -> tuple[list[ImportItem], list[str], list[str]]:
    items: list[ImportItem] = []
    warnings: list[str] = []
    detected_paths: list[str] = []

    codex_mem_root = custom_path.expanduser().resolve() if custom_path else (user_home / ".codex" / "memories")
    if codex_mem_root.is_file():
        _append_markdown_item(
            items,
            warnings,
            detected_paths,
            codex_mem_root,
            source_id="codex",
            root=codex_mem_root.parent,
            default_category=default_category or "note",
            workspace=default_workspace,
            applicability=default_applicability,
            extra_tags=extra_tags,
        )
        return items, warnings, detected_paths

    if codex_mem_root.is_dir():
        # 1. rollout_summaries/*.md
        roll_dir = codex_mem_root / "rollout_summaries"
        if roll_dir.is_dir():
            for fp in sorted(roll_dir.glob("*.md")):
                if not fp.is_file():
                    continue
                _append_markdown_item(
                    items,
                    warnings,
                    detected_paths,
                    fp,
                    source_id="codex",
                    root=codex_mem_root,
                    default_category=default_category or "rollout",
                    workspace=default_workspace,
                    applicability=default_applicability,
                    extra_tags=extra_tags,
                )

        # 2. skills/*/SKILL.md
        skills_dir = codex_mem_root / "skills"
        if skills_dir.is_dir():
            for fp in sorted(skills_dir.glob("*/SKILL.md")):
                if not fp.is_file():
                    continue
                _append_markdown_item(
                    items,
                    warnings,
                    detected_paths,
                    fp,
                    source_id="codex",
                    root=codex_mem_root,
                    default_category=default_category or "runbook",
                    workspace=default_workspace,
                    applicability=default_applicability,
                    extra_tags=extra_tags,
                )

        # 3. memory_summary.md -> parse by ## sections
        summary_file = codex_mem_root / "memory_summary.md"
        if summary_file.is_file():
            txt, warn = _safe_read_text(summary_file, root=codex_mem_root)
            if warn:
                warnings.append(warn)
            if txt:
                cleaned = _strip_managed_blocks(txt)
                secs = _split_markdown_by_headings(cleaned, min_level=2, max_level=2)
                for sec_title, sec_body in secs:
                    low = sec_title.lower()
                    if "what's in memory" in low:
                        continue
                    cat = default_category or ("preference" if "preference" in low else ("tip" if "tip" in low else "note"))
                    it = _make_item(
                        source_id="codex",
                        source_key=f"memory_summary.md::{sec_title}",
                        origin_label=f"{summary_file} · {sec_title}",
                        title=f"Codex {sec_title}" if sec_title else "Codex Summary",
                        body=sec_body,
                        category=cat,
                        workspace=default_workspace,
                        applicability=default_applicability,
                        tags=extra_tags,
                    )
                    if it:
                        items.append(it)
                        detected_paths.append(str(summary_file))

        # 4. MEMORY.md -> split by `# Task Group:` if present
        mem_file = codex_mem_root / "MEMORY.md"
        if mem_file.is_file():
            txt, warn = _safe_read_text(mem_file, root=codex_mem_root)
            if warn:
                warnings.append(warn)
            if txt:
                _, body = _parse_yaml_frontmatter(txt)
                secs = _split_markdown_by_headings(body, min_level=1, max_level=1)
                tg_secs = [(t, b) for t, b in secs if t.lower().startswith("task group:")]
                if tg_secs:
                    for sec_title, sec_body in tg_secs:
                        clean_t = sec_title.split(":", 1)[1].strip() or sec_title
                        ws_m = re.search(r"\[workspace:\s*([^\]]+)\]", sec_body, flags=re.IGNORECASE)
                        ws = ws_m.group(1).strip() if ws_m else default_workspace
                        it = _make_item(
                            source_id="codex",
                            source_key=f"MEMORY.md::{clean_t}",
                            origin_label=f"{mem_file} · {clean_t}",
                            title=clean_t,
                            body=sec_body,
                            category=default_category or "note",
                            workspace=ws,
                            applicability=default_applicability,
                            tags=[*extra_tags, "codex-handbook"],
                        )
                        if it:
                            items.append(it)
                            detected_paths.append(str(mem_file))
                else:
                    it, _ = _parse_markdown_file_item(
                        mem_file,
                        source_id="codex",
                        root=codex_mem_root,
                        default_category=default_category or "note",
                        workspace=default_workspace,
                        applicability=default_applicability,
                        extra_tags=extra_tags,
                    )
                    if it:
                        items.append(it)
                        detected_paths.append(str(mem_file))

    # Avoid re-importing ~/.codex/AGENTS.md if it is already a TriMemory sync target
    if custom_path is None:
        codex_agents = user_home / ".codex" / "AGENTS.md"
        if codex_agents.is_file() and codex_agents.resolve() not in sync_targets:
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                codex_agents,
                source_id="codex",
                root=user_home / ".codex",
                default_category=default_category or "tip",
                workspace=default_workspace,
                applicability=default_applicability,
                extra_tags=[*extra_tags, "codex-agents"],
            )

    return items, warnings, detected_paths


def _scan_windsurf(
    *,
    user_home: Path,
    custom_path: Path | None,
    default_category: str,
    default_workspace: str,
    default_applicability: str,
    extra_tags: list[str],
) -> tuple[list[ImportItem], list[str], list[str]]:
    items: list[ImportItem] = []
    warnings: list[str] = []
    detected_paths: list[str] = []

    if custom_path is not None:
        base = custom_path.expanduser().resolve()
        if base.is_file():
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                base,
                source_id="windsurf",
                root=base.parent,
                default_category=default_category or "tip",
                workspace=default_workspace or _infer_repo_workspace(base),
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
            return items, warnings, detected_paths
        if not base.is_dir():
            warnings.append(f"path not found: {base}")
            return items, warnings, detected_paths
        ws = default_workspace or _infer_repo_workspace(base)
        files_to_read: list[Path] = []
        if (base / ".windsurfrules").is_file():
            files_to_read.append(base / ".windsurfrules")
        for sub in (base / ".windsurf" / "rules", base / ".windsurf" / "memories"):
            if sub.is_dir():
                files_to_read.extend(sorted(p for p in sub.rglob("*") if p.is_file() and p.suffix.lower() in _TEXT_EXTS))
        if not files_to_read:
            files_to_read.extend(sorted(p for p in base.glob("*") if p.is_file() and p.suffix.lower() in _TEXT_EXTS))
        for fp in files_to_read[:MAX_SCAN_FILES]:
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                fp,
                source_id="windsurf",
                root=base,
                default_category=default_category or "tip",
                workspace=ws,
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
        return items, warnings, detected_paths

    ws_mem_dir = user_home / ".codeium" / "windsurf" / "memories"
    if ws_mem_dir.is_dir():
        for fp in sorted(ws_mem_dir.rglob("*")):
            if not fp.is_file() or fp.suffix.lower() not in _TEXT_EXTS:
                continue
            cat = default_category or ("tip" if "rule" in fp.stem.lower() else "note")
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                fp,
                source_id="windsurf",
                root=ws_mem_dir,
                default_category=cat,
                workspace=default_workspace,
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
    return items, warnings, detected_paths


def _scan_cursor(
    *,
    user_home: Path,
    custom_path: Path | None,
    default_category: str,
    default_workspace: str,
    default_applicability: str,
    extra_tags: list[str],
) -> tuple[list[ImportItem], list[str], list[str]]:
    items: list[ImportItem] = []
    warnings: list[str] = []
    detected_paths: list[str] = []

    if custom_path is not None:
        base = custom_path.expanduser().resolve()
        if base.is_file():
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                base,
                source_id="cursor",
                root=base.parent,
                default_category=default_category or "tip",
                workspace=default_workspace or _infer_repo_workspace(base),
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
            return items, warnings, detected_paths
        if not base.is_dir():
            warnings.append(f"path not found: {base}")
            return items, warnings, detected_paths
        ws = default_workspace or _infer_repo_workspace(base)
        files_to_read: list[Path] = []
        if (base / ".cursorrules").is_file():
            files_to_read.append(base / ".cursorrules")
        rules_sub = base / ".cursor" / "rules"
        if rules_sub.is_dir():
            files_to_read.extend(sorted(p for p in rules_sub.rglob("*") if p.is_file() and p.suffix.lower() in _TEXT_EXTS))
        if not files_to_read:
            files_to_read.extend(sorted(p for p in base.rglob("*") if p.is_file() and p.suffix.lower() in _TEXT_EXTS))
        for fp in files_to_read[:MAX_SCAN_FILES]:
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                fp,
                source_id="cursor",
                root=base,
                default_category=default_category or "tip",
                workspace=ws,
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
        return items, warnings, detected_paths

    user_rules = user_home / ".cursor" / "rules"
    if user_rules.is_dir():
        for fp in sorted(user_rules.rglob("*")):
            if not fp.is_file() or fp.suffix.lower() not in _TEXT_EXTS:
                continue
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                fp,
                source_id="cursor",
                root=user_rules,
                default_category=default_category or "tip",
                workspace=default_workspace,
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
    return items, warnings, detected_paths


def _scan_cline(
    *,
    user_home: Path,
    custom_path: Path | None,
    default_category: str,
    default_workspace: str,
    default_applicability: str,
    extra_tags: list[str],
) -> tuple[list[ImportItem], list[str], list[str]]:
    items: list[ImportItem] = []
    warnings: list[str] = []
    detected_paths: list[str] = []

    if custom_path is not None:
        base = custom_path.expanduser().resolve()
        if base.is_file():
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                base,
                source_id="cline",
                root=base.parent,
                default_category=default_category or "note",
                workspace=default_workspace or _infer_repo_workspace(base),
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
            return items, warnings, detected_paths
        if not base.is_dir():
            warnings.append(f"path not found: {base}")
            return items, warnings, detected_paths
        ws = default_workspace or _infer_repo_workspace(base)
        candidates: list[tuple[Path, str, list[str]]] = []
        for single in (base / ".clinerules", base / ".roorules"):
            if single.is_file():
                candidates.append((single, default_category or "tip", []))
            elif single.is_dir():
                for fp in sorted(single.rglob("*")):
                    if fp.is_file() and fp.suffix.lower() in _TEXT_EXTS:
                        candidates.append((fp, default_category or "tip", []))
        for sub, cat, tag in (
            (base / ".roo" / "rules", default_category or "tip", ["roo-code"]),
            (base / "memory-bank", default_category or "note", ["memory-bank"]),
        ):
            if sub.is_dir():
                for fp in sorted(sub.rglob("*")):
                    if fp.is_file() and fp.suffix.lower() in _TEXT_EXTS:
                        candidates.append((fp, cat, tag))
        if not candidates:
            for fp in sorted(base.rglob("*")):
                if fp.is_file() and fp.suffix.lower() in _TEXT_EXTS:
                    candidates.append((fp, default_category or "note", []))
        for fp, cat, extra in candidates[:MAX_SCAN_FILES]:
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                fp,
                source_id="cline",
                root=base,
                default_category=cat,
                workspace=ws,
                applicability=default_applicability,
                extra_tags=[*extra_tags, *extra],
            )
        return items, warnings, detected_paths

    for root_dir, tag in (
        (user_home / "Documents" / "Cline" / "Rules", "cline-global"),
        (user_home / ".cline" / "rules", "cline-global"),
        (user_home / ".roo" / "rules", "roo-global"),
    ):
        if not root_dir.is_dir():
            continue
        for fp in sorted(root_dir.rglob("*")):
            if not fp.is_file() or fp.suffix.lower() not in _TEXT_EXTS:
                continue
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                fp,
                source_id="cline",
                root=root_dir,
                default_category=default_category or "tip",
                workspace=default_workspace,
                applicability=default_applicability,
                extra_tags=[*extra_tags, tag],
            )
    return items, warnings, detected_paths


def _scan_opencode(
    *,
    user_home: Path,
    custom_path: Path | None,
    sync_targets: set[Path],
    default_category: str,
    default_workspace: str,
    default_applicability: str,
    extra_tags: list[str],
) -> tuple[list[ImportItem], list[str], list[str]]:
    items: list[ImportItem] = []
    warnings: list[str] = []
    detected_paths: list[str] = []

    if custom_path is not None:
        base = custom_path.expanduser().resolve()
        if base.is_file():
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                base,
                source_id="opencode",
                root=base.parent,
                default_category=default_category or "note",
                workspace=default_workspace or _infer_repo_workspace(base),
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
            return items, warnings, detected_paths
        if not base.is_dir():
            warnings.append(f"path not found: {base}")
            return items, warnings, detected_paths
        ws = default_workspace or _infer_repo_workspace(base)
        candidates: list[tuple[Path, str, list[str]]] = []
        for fp, tag in (
            (base / "GEMINI.md", "gemini-cli"),
            (base / ".github" / "copilot-instructions.md", "copilot"),
            (base / "AGENTS.md", "agents-md"),
        ):
            if fp.is_file() and fp.resolve() not in sync_targets:
                candidates.append((fp, default_category or "tip", [tag]))
        inst_dir = base / ".github" / "instructions"
        if inst_dir.is_dir():
            for fp in sorted(inst_dir.glob("*.md")):
                if fp.is_file():
                    candidates.append((fp, default_category or "tip", ["copilot"]))
        mem_dir = base / "memory"
        if mem_dir.is_dir():
            for fp in sorted(mem_dir.rglob("*.md")):
                if fp.is_file():
                    candidates.append((fp, default_category or "note", []))
        for fp, cat, extra in candidates[:MAX_SCAN_FILES]:
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                fp,
                source_id="opencode",
                root=base,
                default_category=cat,
                workspace=ws,
                applicability=default_applicability,
                extra_tags=[*extra_tags, *extra],
            )
        return items, warnings, detected_paths

    # Auto-detect OpenCode global config + Gemini CLI ~/.gemini/GEMINI.md
    oc_dir = user_home / ".config" / "opencode"
    if oc_dir.is_dir():
        oc_agents = oc_dir / "AGENTS.md"
        if oc_agents.is_file() and oc_agents.resolve() not in sync_targets:
            _append_markdown_item(
                items,
                warnings,
                detected_paths,
                oc_agents,
                source_id="opencode",
                root=oc_dir,
                default_category=default_category or "tip",
                workspace=default_workspace,
                applicability=default_applicability,
                extra_tags=[*extra_tags, "opencode"],
            )
        oc_mem = oc_dir / "memory"
        if oc_mem.is_dir():
            for fp in sorted(oc_mem.rglob("*.md")):
                if not fp.is_file():
                    continue
                _append_markdown_item(
                    items,
                    warnings,
                    detected_paths,
                    fp,
                    source_id="opencode",
                    root=oc_dir,
                    default_category=default_category or "note",
                    workspace=default_workspace,
                    applicability=default_applicability,
                    extra_tags=[*extra_tags, "opencode"],
                )

    gemini_md = user_home / ".gemini" / "GEMINI.md"
    if gemini_md.is_file() and gemini_md.resolve() not in sync_targets:
        _append_markdown_item(
            items,
            warnings,
            detected_paths,
            gemini_md,
            source_id="opencode",
            root=user_home / ".gemini",
            default_category=default_category or "tip",
            workspace=default_workspace,
            applicability=default_applicability,
            extra_tags=[*extra_tags, "gemini-cli"],
        )

    return items, warnings, detected_paths


def _scan_markdown_folder(
    *,
    custom_path: Path | None,
    memory_home: Path,
    default_category: str,
    default_workspace: str,
    default_applicability: str,
    extra_tags: list[str],
) -> tuple[list[ImportItem], list[str], list[str]]:
    items: list[ImportItem] = []
    warnings: list[str] = []
    detected_paths: list[str] = []
    if custom_path is None:
        return items, warnings, detected_paths

    base = custom_path.expanduser().resolve()
    if not base.exists():
        warnings.append(f"path not found: {base}")
        return items, warnings, detected_paths

    if base.is_file():
        if base.suffix.lower() == ".json":
            txt, warn = _safe_read_text(base, root=base.parent)
            if warn:
                warnings.append(warn)
            if txt:
                j_items, j_warns = parse_exported_text(
                    txt,
                    source_id="markdown",
                    origin_label=str(base),
                    default_category=default_category or "note",
                    default_workspace=default_workspace,
                    default_applicability=default_applicability,
                    extra_tags=extra_tags,
                )
                items.extend(j_items)
                warnings.extend(j_warns)
                if j_items:
                    detected_paths.append(str(base))
            return items, warnings, detected_paths

        _append_markdown_item(
            items,
            warnings,
            detected_paths,
            base,
            source_id="markdown",
            root=base.parent,
            default_category=default_category or "note",
            workspace=default_workspace or _infer_repo_workspace(base),
            applicability=default_applicability,
            extra_tags=extra_tags,
        )
        return items, warnings, detected_paths

    ws = default_workspace or (_infer_repo_workspace(base) if (base / ".git").exists() else "")
    found_files: list[Path] = []
    for root_str, dirnames, filenames in os.walk(base, followlinks=False):
        cur_dir = Path(root_str)
        if _is_inside_dir(cur_dir, memory_home):
            dirnames[:] = []
            continue
        # Prune ignored & non-rule hidden directories
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in _SKIP_DIR_NAMES or d.lower() in _SENSITIVE_DIR_NAMES:
                continue
            if d.startswith(".") and d not in _ALLOWED_HIDDEN_RULE_DIRS:
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fp = cur_dir / fname
            lower = fname.lower()
            if lower in _ALLOWED_HIDDEN_RULE_FILES or fp.suffix.lower() in _TEXT_EXTS:
                if fname.startswith(".") and lower not in _ALLOWED_HIDDEN_RULE_FILES:
                    continue
                found_files.append(fp)
                if len(found_files) >= MAX_SCAN_FILES:
                    warnings.append(f"scan capped at {MAX_SCAN_FILES} files under {base}")
                    break
        if len(found_files) >= MAX_SCAN_FILES:
            break

    for fp in found_files:
        cat = default_category or (
            "tip"
            if (
                fp.name.lower() in _ALLOWED_HIDDEN_RULE_FILES
                or fp.suffix.lower() == ".mdc"
                or fp.name in ("CLAUDE.md", "CLAUDE.local.md", "GEMINI.md", "copilot-instructions.md")
            )
            else "note"
        )
        _append_markdown_item(
            items,
            warnings,
            detected_paths,
            fp,
            source_id="markdown",
            root=base,
            default_category=cat,
            workspace=ws,
            applicability=default_applicability,
            extra_tags=extra_tags,
        )

    return items, warnings, detected_paths


_SCANNER_DISPATCH: dict[str, Callable[..., tuple[list[ImportItem], list[str], list[str]]]] = {
    "claude_code": lambda **kw: _scan_claude_code(
        user_home=kw["user_home"],
        custom_path=kw["custom_path"],
        default_category=kw["default_category"],
        default_workspace=kw["default_workspace"],
        default_applicability=kw["default_applicability"],
        extra_tags=kw["extra_tags"],
    ),
    "codex": lambda **kw: _scan_codex(
        user_home=kw["user_home"],
        custom_path=kw["custom_path"],
        sync_targets=kw["sync_targets"],
        default_category=kw["default_category"],
        default_workspace=kw["default_workspace"],
        default_applicability=kw["default_applicability"],
        extra_tags=kw["extra_tags"],
    ),
    "windsurf": lambda **kw: _scan_windsurf(
        user_home=kw["user_home"],
        custom_path=kw["custom_path"],
        default_category=kw["default_category"],
        default_workspace=kw["default_workspace"],
        default_applicability=kw["default_applicability"],
        extra_tags=kw["extra_tags"],
    ),
    "cursor": lambda **kw: _scan_cursor(
        user_home=kw["user_home"],
        custom_path=kw["custom_path"],
        default_category=kw["default_category"],
        default_workspace=kw["default_workspace"],
        default_applicability=kw["default_applicability"],
        extra_tags=kw["extra_tags"],
    ),
    "cline": lambda **kw: _scan_cline(
        user_home=kw["user_home"],
        custom_path=kw["custom_path"],
        default_category=kw["default_category"],
        default_workspace=kw["default_workspace"],
        default_applicability=kw["default_applicability"],
        extra_tags=kw["extra_tags"],
    ),
    "opencode": lambda **kw: _scan_opencode(
        user_home=kw["user_home"],
        custom_path=kw["custom_path"],
        sync_targets=kw["sync_targets"],
        default_category=kw["default_category"],
        default_workspace=kw["default_workspace"],
        default_applicability=kw["default_applicability"],
        extra_tags=kw["extra_tags"],
    ),
    "markdown": lambda **kw: _scan_markdown_folder(
        custom_path=kw["custom_path"],
        memory_home=kw["home"],
        default_category=kw["default_category"],
        default_workspace=kw["default_workspace"],
        default_applicability=kw["default_applicability"],
        extra_tags=kw["extra_tags"],
    ),
}


def _scan_local_source(
    source_id: str,
    *,
    home: Path,
    user_home: Path,
    custom_path: Path | None,
    sync_targets: set[Path],
    default_category: str = "",
    default_workspace: str = "",
    default_applicability: str = "universal",
    extra_tags: list[str] | None = None,
) -> tuple[list[ImportItem], list[str], list[str]]:
    scanner = _SCANNER_DISPATCH.get(source_id)
    if scanner is None:
        raise ValueError(f"unsupported local import source: {source_id}")
    return scanner(
        home=home,
        user_home=user_home,
        custom_path=custom_path,
        sync_targets=sync_targets,
        default_category=default_category,
        default_workspace=default_workspace,
        default_applicability=default_applicability,
        extra_tags=list(extra_tags or []),
    )

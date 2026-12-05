from __future__ import annotations

import hashlib
import os
import re
import shlex
import stat
import tempfile
from pathlib import Path
from typing import Any
from uuid import uuid4

from .models import MANAGED_BLOCK_BEGIN, MANAGED_BLOCK_END
from .rules import classify_l0_rule_priority, split_rule_blocks

# Antigravity enforces a 24,000-byte per-rule-file hard limit (truncating beyond 24 KB),
# and Codex enforces a 32,768-byte default project_doc_max_bytes limit.
# Keeping synced target files within 23,000 bytes guarantees zero mid-block truncation.
DEFAULT_MAX_TARGET_FILE_BYTES = 23_000


class _InsufficientSpaceError(ValueError):
    pass


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _trim_lines_to_bytes(text: str, budget: int) -> str:
    if budget <= 0:
        return ""
    if _utf8_len(text) <= budget:
        return text
    kept: list[str] = []
    used = 0
    for line in text.splitlines():
        cost = _utf8_len(line) + (1 if kept else 0)
        if used + cost > budget:
            break
        kept.append(line)
        used += cost
    return "\n".join(kept)


def _select_tail_blocks(blocks: list[str], budget: int, omitted_hint_fmt: str) -> str:
    if not blocks or budget <= 0:
        return ""
    blocks = [b for b in blocks if b.strip()]
    formatted = ["- " + b.rstrip() for b in blocks]
    full_text = "\n".join(formatted)
    if _utf8_len(full_text) <= budget:
        return full_text

    # Reserve room for the omitted-count notice line so readers know more items exist in L0.
    sample_hint = omitted_hint_fmt.format(count=len(formatted))
    inner_budget = max(0, budget - _utf8_len(sample_hint) - 2)
    chosen_indices: list[int] = []
    used = 0
    for index in sorted(range(len(blocks)), key=lambda i: (classify_l0_rule_priority(blocks[i]), -i)):
        item = formatted[index]
        cost = _utf8_len(item) + (1 if chosen_indices else 0)
        if used + cost > inner_budget:
            continue
        chosen_indices.append(index)
        used += cost
    chosen = [formatted[i] for i in sorted(chosen_indices)]
    omitted = len(formatted) - len(chosen)
    if omitted > 0:
        notice = omitted_hint_fmt.format(count=omitted)
        return (notice + "\n" + "\n".join(chosen)).strip() if chosen else _trim_lines_to_bytes(notice, budget)
    return "\n".join(chosen)


def _compact_whats_in_memory(body: str, budget: int, full_l0_path: Path) -> str:
    stripped = body.strip()
    if not stripped or budget <= 0:
        return ""
    if _utf8_len(stripped) <= budget:
        return stripped
    # Split by ### <Project> blocks; keep most recent / tail blocks (v2 + latest updates).
    matches = list(re.finditer(r"(?m)^###[ \t]+[^\r\n]+", stripped))
    if not matches:
        return _trim_lines_to_bytes(stripped, budget)
    blocks: list[str] = []
    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(stripped)
        blocks.append(stripped[match.start():end].strip())
    notice_tpl = f"- _({{count}} additional project routing entries are stored in `{full_l0_path}` and `MEMORY.md`)_"
    inner_budget = max(0, budget - _utf8_len(notice_tpl.format(count=len(blocks))) - 4)
    chosen_rev: list[str] = []
    used = 0
    for blk in reversed(blocks):
        cost = _utf8_len(blk) + (2 if chosen_rev else 0)
        if used + cost > inner_budget:
            continue
        chosen_rev.append(blk)
        used += cost
    chosen = list(reversed(chosen_rev))
    omitted = len(blocks) - len(chosen)
    parts = [notice_tpl.format(count=omitted)] if omitted > 0 else []
    parts.extend(chosen)
    return _trim_lines_to_bytes("\n\n".join(parts), budget)


def _compact_l0_summary(l0_summary: str, memory_home: Path, body_budget: int,
                        full_l0_path: Path | None = None) -> str:
    if body_budget <= 0 or not l0_summary.strip():
        return ""
    full_l0_path = full_l0_path or Path(memory_home).expanduser().resolve() / "index" / "memory_summary.md"
    sec_matches = list(re.finditer(r"(?m)^##[ \t]+([^\r\n]+)\r?$", l0_summary))
    if not sec_matches:
        return _trim_lines_to_bytes(l0_summary.strip(), body_budget)

    sections: list[tuple[str, str]] = []
    for idx, match in enumerate(sec_matches):
        end = sec_matches[idx + 1].start() if idx + 1 < len(sec_matches) else len(l0_summary)
        sections.append((match.group(1).strip(), l0_summary[match.end():end].strip()))

    rendered_sections: list[str] = []
    remaining = body_budget
    for idx, (heading, sec_body) in enumerate(sections):
        header_line = f"## {heading}\n"
        header_cost = _utf8_len(header_line) + (2 if rendered_sections else 0)
        if remaining <= header_cost + 40:
            break
        lower = heading.casefold()
        avail = remaining - header_cost
        if lower == "user profile":
            cap = min(avail, max(800, int(body_budget * 0.20)))
            content = _trim_lines_to_bytes(sec_body, cap)
        elif lower == "user preferences":
            cap = min(avail, max(1200, int(body_budget * 0.30)))
            _, blocks = split_rule_blocks(sec_body)
            content = _select_tail_blocks(
                blocks,
                cap,
                f"- _({{count}} earlier preferences are stored in `{full_l0_path}`)_",
            ) if blocks else _trim_lines_to_bytes(sec_body, cap)
        elif lower == "general tips":
            cap = min(avail, max(1500, int(body_budget * 0.34)))
            _, blocks = split_rule_blocks(sec_body)
            content = _select_tail_blocks(
                blocks,
                cap,
                f"- _({{count}} additional engineering tips are stored in `{full_l0_path}`; search or read as needed)_",
            ) if blocks else _trim_lines_to_bytes(sec_body, cap)
        elif lower == "what's in memory":
            content = _compact_whats_in_memory(sec_body, avail, full_l0_path)
        else:
            left = len(sections) - idx
            cap = avail // max(1, left)
            content = _trim_lines_to_bytes(sec_body, cap)

        if content.strip():
            chunk = header_line + content.strip()
            cost = _utf8_len(chunk) + (2 if rendered_sections else 0)
            if cost <= remaining:
                rendered_sections.append(chunk)
                remaining -= cost

    return "\n\n".join(rendered_sections)


def build_managed_block(l0_summary: str, memory_home: Path, *, max_bytes: int | None = None,
                        full_l0_path: Path | None = None, for_agent: str = "") -> str:
    home = Path(memory_home).expanduser().resolve()
    full_l0_path = full_l0_path or home / "index/memory_summary.md"
    paths = " ".join(shlex.quote(str(home / name)) for name in ("MEMORY.md", "rollouts", "notes", "runbooks"))
    agent_filter = " --for-agent " + for_agent if for_agent in ("agy", "codex") else ""
    if for_agent == "agy":
        excl_note = "; excludes `codex_only` records"
    elif for_agent == "codex":
        excl_note = "; excludes `agy_only` records"
    else:
        excl_note = ""
    memory_md_q = shlex.quote(str(home / "MEMORY.md"))
    try:
        l0_rel_label = str(Path(full_l0_path).expanduser().resolve().relative_to(home))
    except ValueError:
        l0_rel_label = str(full_l0_path)
    mem_open = f'<trimemory root="{home}" cli="~/.local/bin/trimemory">'
    mem_close = "</trimemory>"
    l0_open = (
        f'<l0_memory_summary source="{l0_rel_label}" '
        'note="Auto-consolidated L0 TriMemory summary (hot rules & routing); static host rules above <trimemory> take precedence.">'
    )
    l0_close = "</l0_memory_summary>"
    base_guide = [
        mem_open,
        f"Progressive 3-tier memory recall (root: `{home}`, CLI: `~/.local/bin/trimemory`):",
        f"1. **L0 Routing (`{l0_rel_label}`)**: Read global invariants and the `What's in Memory` routing map inside `<l0_memory_summary>` below.",
        f'2. **L1 Handbook (`MEMORY.md`)**: When a task matches a project or domain in `What\'s in Memory`, locate the `# Task Group:` line range via `grep -n "^# Task Group:" {memory_md_q}` and read only that section (check its `[applicability]` header).',
        "3. **L2 Details (`runbooks/` · `notes/` · `rollouts/` · SQLite)**: For raw troubleshooting logs, helper scripts, or rollout history, read the files listed under that section's `## Linked L2 Records` / `## 关联 L2 档案`, or run:",
        f'   - `~/.local/bin/trimemory search "<query>"{agent_filter}` — compact search across disk Markdown + SQLite-only rollouts{excl_note}',
        '   - `~/.local/bin/trimemory show "<id-or-slug>"` — reads full record including SQLite-only rollouts (unfiltered; increments `recall_count`)',
        f'   - `grep -rn -i "<query>" {paths}` — searches raw L1/L2 disk files only (unfiltered)',
    ]

    # Antigravity natively expands @[label](/abs/path) in memory when loading AGENTS.md,
    # keeping AGENTS.md concise on disk while enforcing the 24KB expanded per-file cap.
    if for_agent == "agy" and full_l0_path.is_file():
        try:
            disk_l0 = full_l0_path.read_text(encoding="utf-8")
        except OSError:
            disk_l0 = None
        if disk_l0 is not None and disk_l0.strip() == l0_summary.strip():
            include_line = f"@[trimemory_agy]({full_l0_path})"
            include_parts = [MANAGED_BLOCK_BEGIN, *base_guide]
            if disk_l0.strip():
                include_parts.extend(["", l0_open, include_line, l0_close])
            include_parts.extend([mem_close, MANAGED_BLOCK_END])
            include_block = "\n".join(include_parts)
            expanded_cost = (
                _utf8_len(include_block) - _utf8_len(include_line) + _utf8_len(disk_l0)
                if disk_l0.strip()
                else _utf8_len(include_block)
            )
            if max_bytes is None or expanded_cost <= max_bytes:
                return include_block

    parts = [MANAGED_BLOCK_BEGIN, *base_guide]
    if l0_summary.strip():
        parts.extend(["", l0_open, l0_summary.strip(), l0_close])
    parts.extend([mem_close, MANAGED_BLOCK_END])
    full_block = "\n".join(parts)

    if max_bytes is None or _utf8_len(full_block) <= max_bytes:
        return full_block

    compact_guide = [
        *base_guide,
        f"- Note: Full L0 summary lives at `{full_l0_path}`; inline content below is compacted to stay within the 24KB per-file limit.",
    ]
    shell_empty = "\n".join([MANAGED_BLOCK_BEGIN, *compact_guide, "", l0_open, l0_close, mem_close, MANAGED_BLOCK_END])
    body_budget = max_bytes - _utf8_len(shell_empty) - 2
    if body_budget <= 80:
        minimal = "\n".join([MANAGED_BLOCK_BEGIN,
                             mem_open,
                             f"Read the full L0 memory summary: `{full_l0_path}`.",
                             mem_close,
                             MANAGED_BLOCK_END])
        # A pointer is useful only when the file contains this exact view. In
        # particular, an ad-hoc or client-specific view must not silently
        # fall back to a missing or stale shared file.
        if _utf8_len(minimal) <= max_bytes:
            try:
                if full_l0_path.read_text(encoding="utf-8").strip() == l0_summary.strip():
                    return minimal
            except (OSError, UnicodeError):
                pass
        raise _InsufficientSpaceError("insufficient space for a usable memory reference")

    compact_body = _compact_l0_summary(l0_summary, home, body_budget, full_l0_path)
    if not compact_body.strip():
        minimal = "\n".join([MANAGED_BLOCK_BEGIN,
                             mem_open,
                             f"Read the full L0 memory summary: `{full_l0_path}`.",
                             mem_close,
                             MANAGED_BLOCK_END])
        if _utf8_len(minimal) <= max_bytes:
            try:
                if full_l0_path.read_text(encoding="utf-8").strip() == l0_summary.strip():
                    return minimal
            except (OSError, UnicodeError):
                pass
        raise _InsufficientSpaceError("insufficient space for a usable memory reference")
    compact_parts = [MANAGED_BLOCK_BEGIN, *compact_guide, "", l0_open, compact_body.strip(), l0_close, mem_close, MANAGED_BLOCK_END]
    return "\n".join(compact_parts)


def _atomic_write(path: Path, content: str, mode: int = 0o600) -> None:
    fd, name = tempfile.mkstemp(prefix=".trimemory-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def infer_target_view(target: str | Path, target_views: dict[str, str] | None = None) -> str:
    path = Path(target).expanduser()
    overrides = target_views or {}
    explicit = overrides.get(str(target), overrides.get(str(path)))
    if explicit is None and overrides:
        norm_target = str(path)
        for key, value in overrides.items():
            if str(Path(key).expanduser()) == norm_target:
                explicit = value
                break
    if explicit is not None:
        if explicit not in ("shared", "agy", "codex"):
            raise ValueError("invalid target view: " + str(explicit))
        return explicit
    for component in reversed(path.parts):
        name = component.lower()
        if name == ".codex":
            return "codex"
        if name == ".gemini" or name.startswith("antigravity"):
            return "agy"
    return "shared"


def prune_sync_backups(backup_dir: Path, *, keep: int = 20, newest: Path | None = None) -> list[Path]:
    """Keep only the newest `keep` backups per `{filename}.{fingerprint}` target prefix."""
    if keep < 0 or not backup_dir.is_dir():
        return []
    grouped: dict[str, list[Path]] = {}
    for entry in backup_dir.iterdir():
        if not entry.name.endswith(".bak") or not entry.is_file():
            continue
        stem = entry.name[:-4]
        target_prefix = stem.rsplit(".", 1)[0] if "." in stem else stem
        grouped.setdefault(target_prefix, []).append(entry)
    removed: list[Path] = []
    for paths in grouped.values():
        if len(paths) <= keep:
            continue
        def _sort_key(path: Path) -> tuple[int, int, str]:
            try:
                mtime_ns = path.stat().st_mtime_ns
            except OSError:
                mtime_ns = 0
            return (1 if newest is not None and path == newest else 0, mtime_ns, path.name)
        ranked = sorted(paths, key=_sort_key, reverse=True)
        for stale in ranked[keep:]:
            try:
                stale.unlink(missing_ok=True)
                removed.append(stale)
            except OSError:
                pass
    return removed


def sync_instruction_targets(*, l0_summary: str, targets: list[str], memory_home: Path,
                             dry_run: bool = False,
                             max_target_file_bytes: int | None = DEFAULT_MAX_TARGET_FILE_BYTES,
                             l0_by_view: dict[str, str] | None = None,
                             target_views: dict[str, str] | None = None) -> list[dict[str, Any]]:
    if target_views is None:
        from .config import load_config
        target_views = load_config(memory_home).target_views
    results: list[dict[str, Any]] = []
    for target in targets:
        path = Path(target).expanduser()
        view = infer_target_view(target, target_views) if l0_by_view is not None else "shared"
        target_view_summary = (l0_by_view or {}).get(view)
        target_summary = target_view_summary or l0_summary
        index = Path(memory_home).expanduser().resolve() / "index"
        full_l0_path = index / ("summary_" + view + ".md")
        if view == "shared" or not target_view_summary or not full_l0_path.is_file():
            full_l0_path = index / "memory_summary.md"
        result: dict[str, Any] = {"target": str(path)}
        results.append(result)
        if not path.parent.is_dir():
            result["status"] = "skipped_missing_dir"
            continue
        try:
            # Preserve a target symlink rather than replacing the link itself.
            path = path.resolve()
            exists = path.exists()
            if exists:
                with path.open("r", encoding="utf-8", newline="") as handle:
                    old = handle.read()
            else:
                old = ""
            begins, ends = old.count(MANAGED_BLOCK_BEGIN), old.count(MANAGED_BLOCK_END)
            if begins != ends or begins > 1:
                result["status"] = "invalid_markers"
                continue
            if begins:
                start = old.index(MANAGED_BLOCK_BEGIN)
                end = old.index(MANAGED_BLOCK_END)
                if end < start:
                    result["status"] = "invalid_markers"
                    continue
                prefix = old[:start]
                suffix = old[end + len(MANAGED_BLOCK_END):]
            else:
                separator = "" if not old else ("" if old.endswith("\n\n") else "\n" if old.endswith("\n") else "\n\n")
                prefix = old + separator
                suffix = "\n"

            max_block_bytes: int | None = None
            if max_target_file_bytes is not None:
                outer_cost = _utf8_len(prefix) + _utf8_len(suffix)
                max_block_bytes = max(0, max_target_file_bytes - outer_cost)

            block = build_managed_block(target_summary, memory_home, max_bytes=max_block_bytes,
                                        full_l0_path=full_l0_path, for_agent=view)
            unbounded_block = build_managed_block(target_summary, memory_home,
                                                  full_l0_path=full_l0_path, for_agent=view)
            new = prefix + block + suffix
            eff_max_bytes = (
                int(max_target_file_bytes)
                if max_target_file_bytes is not None
                else DEFAULT_MAX_TARGET_FILE_BYTES
            )
            result["bytes"] = _utf8_len(new)
            include_token = f"@[trimemory_agy]({full_l0_path})"
            if include_token in block and full_l0_path.is_file():
                result["expanded_bytes"] = _utf8_len(new) - _utf8_len(include_token) + _utf8_len(full_l0_path.read_text(encoding="utf-8"))
            else:
                result["expanded_bytes"] = result["bytes"]
            result["max_bytes"] = eff_max_bytes
            result["usage_ratio"] = round(result["expanded_bytes"] / eff_max_bytes, 4) if eff_max_bytes > 0 else 0.0
            result["compacted"] = block != unbounded_block
            if max_target_file_bytes is not None and result["expanded_bytes"] > max_target_file_bytes:
                raise _InsufficientSpaceError("synced target would exceed the file size limit")
            if new == old:
                result["status"] = "unchanged"
                continue
            if dry_run:
                result["status"] = "would_update"
                continue
            if exists:
                backup_dir = Path(memory_home) / "sync" / "backups"
                backup_dir.mkdir(parents=True, exist_ok=True)
                fingerprint = hashlib.sha256(str(path).encode()).hexdigest()[:12]
                backup = backup_dir / f"{path.name}.{fingerprint}.{uuid4().hex}.bak"
                _atomic_write(backup, old)
                prune_sync_backups(backup_dir, keep=20, newest=backup)
                result["backup"] = str(backup)
            mode = stat.S_IMODE(path.stat().st_mode) if exists else 0o600
            _atomic_write(path, new, mode)
            result["status"] = "updated"
        except _InsufficientSpaceError as exc:
            eff_max_err = (
                int(max_target_file_bytes)
                if max_target_file_bytes is not None
                else DEFAULT_MAX_TARGET_FILE_BYTES
            )
            result.setdefault("max_bytes", eff_max_err)
            result.update(status="error", error_code="insufficient_space", error=str(exc))
        except (OSError, UnicodeError) as exc:
            result.update(status="error", error=str(exc))
    return results

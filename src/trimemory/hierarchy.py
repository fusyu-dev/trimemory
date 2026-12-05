from __future__ import annotations

__doc__ = """Deterministic L0/L1/L2 reference parsing, link auditing, repointing, and workspace routing."""

import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from .models import MemoryRecord, SafetyGateError, VALID_APPLICABILITIES

GROUP_HEADING_RE = re.compile(r"(?m)^# Task Group:[ \t]*(.+?)[ \t]*$")
REF_HEADING_RE = re.compile(r"(?m)^##[ \t]+(?:关联 L2 档案|Linked L2 Records)[ \t]*$")
# Matches either a paired `` `slug` (`id`) `` unit or a standalone `` `token` ``.
REF_UNIT_RE = re.compile(r"`([^`\n]+)`(?:\s*\(`([^`\n]+)`\))?")
L0_GROUP_REF_RE = re.compile(r"`# Task Group:[ \t]*([^`\n\r]+?)[ \t]*`(?:[ \t]*[（(][ \t]*`?(agy_only|codex_only|universal)`?[ \t]*[)）])?")
L0_FILE_REF_RE = re.compile(r"`((?:runbooks|notes|rollouts|skills|rollout_summaries)/[^`\s)>\"']+\.md)`")
_FILE_URL_LINK_RE = re.compile(r"\[([^\]]*)\]\(file://([^)\s#]+)(?:#[^)\s]*)?\)")
_L2_REL_SUBPATH_RE = re.compile(r"(?:^|/)((?:runbooks|notes|rollouts|skills|rollout_summaries)/[^\s)>\"']+\.md)$")
_FENCE_LINE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_GROUP_HEADING_LINE_RE = re.compile(r"^# Task Group:[ \t]*(.+?)[ \t]*$")
_H1_LINE_RE = re.compile(r"^# [^\n]+$")
_H1_OR_H2_LINE_RE = re.compile(r"^##?[ \t]+[^\n]+$")
_REF_HEADING_LINE_RE = re.compile(r"^##[ \t]+(?:关联 L2 档案|Linked L2 Records)[ \t]*$")


def _iter_non_fenced_lines(text: str, base_offset: int = 0) -> list[tuple[int, int, str]]:
    """Return `(line_start, line_end_no_nl, stripped_line)` for lines outside CommonMark code fences."""
    out: list[tuple[int, int, str]] = []
    pos = base_offset
    fence_char = ""
    fence_len = 0
    for raw_line in text.splitlines(keepends=True):
        stripped_nl = raw_line.rstrip("\r\n")
        line_end = pos + len(stripped_nl)
        fm = _FENCE_LINE_RE.match(stripped_nl)
        if fence_char:
            if fm and fm.group(1)[0] == fence_char and len(fm.group(1)) >= fence_len and not fm.group(2).strip():
                fence_char = ""
                fence_len = 0
        elif fm and (fm.group(1)[0] == "~" or "`" not in fm.group(2)):
            fence_char = fm.group(1)[0]
            fence_len = len(fm.group(1))
        else:
            out.append((pos, line_end, stripped_nl))
        pos += len(raw_line)
    return out


def _find_group_spans(handbook: str) -> list[tuple[str, int, int, int]]:
    """Locate fence-aware `# Task Group:` sections as `(title, start, heading_end, section_end)`."""
    non_fenced = _iter_non_fenced_lines(handbook)
    h1_starts: list[int] = []
    group_hits: list[tuple[str, int, int]] = []
    for l_start, l_end, line in non_fenced:
        if _H1_LINE_RE.match(line):
            h1_starts.append(l_start)
            gm = _GROUP_HEADING_LINE_RE.match(line)
            if gm:
                group_hits.append((gm.group(1).strip(), l_start, l_end))
    spans: list[tuple[str, int, int, int]] = []
    for title, g_start, h_end in group_hits:
        g_end = next((pos for pos in h1_starts if pos > g_start), len(handbook))
        spans.append((title, g_start, h_end, g_end))
    return spans


def _find_ref_section_span(chunk: str) -> tuple[int, int, int] | None:
    """Locate fence-aware `## 关联 L2 档案` section within a group chunk as `(h_start, h_end, sec_end)`."""
    non_fenced = _iter_non_fenced_lines(chunk)
    ref_hit: tuple[int, int] | None = None
    for l_start, l_end, line in non_fenced:
        if ref_hit is None:
            if _REF_HEADING_LINE_RE.match(line):
                ref_hit = (l_start, l_end)
        elif _H1_OR_H2_LINE_RE.match(line):
            return ref_hit[0], ref_hit[1], l_start
    if ref_hit is not None:
        return ref_hit[0], ref_hit[1], len(chunk)
    return None


def norm_workspace(ws: str) -> str:
    clean = (ws or "").strip()
    if not clean:
        return ""
    return clean.rstrip("/") or "/"


def same_or_subpath(child: str, parent: str) -> bool:
    c = norm_workspace(child)
    p = norm_workspace(parent)
    if not c or not p:
        return False
    if c == p:
        return True
    if p == "/":
        return c.startswith("/")
    return c.startswith(p + "/")


def workspaces_overlap(ws_a: str, ws_b: str) -> bool:
    return same_or_subpath(ws_a, ws_b) or same_or_subpath(ws_b, ws_a)


def resolve_superseded_records(record: MemoryRecord, tokens: list[str],
                               active_records: list[MemoryRecord]) -> list[MemoryRecord]:
    """Exact IDs are deliberate; a bare slug must identify one compatible record."""
    active = [r for r in active_records if r.is_active and r.clean_status == "active" and r.id != record.id]
    allowed = ("universal", record.applicability) if record.applicability in ("agy_only", "codex_only") else None
    resolved: dict[str, MemoryRecord] = {}
    for token in tokens:
        if token == record.id:
            continue
        exact = next((r for r in active if r.id == token), None)
        if exact is not None:
            candidates = [exact]
        else:
            candidates = [r for r in active if r.slug == token and
                          ((not record.workspace.strip() and not r.workspace.strip()) or
                           (bool(record.workspace.strip()) and bool(r.workspace.strip()) and
                            workspaces_overlap(record.workspace, r.workspace))) and
                          (allowed is None or r.applicability in allowed)]
            if len(candidates) != 1:
                continue
        for candidate in candidates:
            if allowed is None or candidate.applicability in allowed:
                resolved[candidate.id] = candidate
    return list(resolved.values())


def applicability_compatible(rec_applicability: str, group_applicability: str) -> bool:
    r = (rec_applicability or "universal").strip()
    g = (group_applicability or "universal").strip()
    if r == "agy_only" and g == "codex_only":
        return False
    if r == "codex_only" and g == "agy_only":
        return False
    return True


def _alnum_key(text: str) -> str:
    return re.sub(r"[\W_]+", "", text, flags=re.UNICODE).casefold()


def is_ignored_ref_token(token: str) -> bool:
    tok = token.strip()
    if not tok or "<" in tok or ">" in tok:
        return True
    if tok in (
        "trimemory",
        "~/.local/bin/trimemory",
        "agent-mem",
        "~/.local/bin/agent-mem",
        "MEMORY.md",
        "knowledge_base/memory.md",
        "agy_only",
        "codex_only",
        "universal",
    ):
        return True
    return tok.startswith(("trimemory ", "~/.local/bin/trimemory ", "agent-mem ", "~/.local/bin/agent-mem ", "# Task Group:"))


@dataclass
class L2RefItem:
    primary: str
    secondary: str = ""

    @property
    def tokens(self) -> tuple[str, ...]:
        return (self.primary, self.secondary) if self.secondary else (self.primary,)

    @property
    def authoritative_token(self) -> str:
        """For paired `` `slug` (`id`) `` refs, only the exact `id` identifies the record."""
        return self.secondary if self.secondary else self.primary

    @property
    def is_file(self) -> bool:
        return self.primary.startswith(("runbooks/", "notes/", "rollouts/", "skills/", "rollout_summaries/"))

    def render(self) -> str:
        if self.secondary:
            return f"`{self.primary}` (`{self.secondary}`)"
        return f"`{self.primary}`"


def parse_l2_ref_items(ref_body: str) -> list[L2RefItem]:
    items: list[L2RefItem] = []
    seen: set[tuple[str, str]] = set()
    for match in REF_UNIT_RE.finditer(ref_body):
        first = (match.group(1) or "").strip()
        second = (match.group(2) or "").strip()
        if is_ignored_ref_token(first):
            continue
        if second and is_ignored_ref_token(second):
            second = ""
        key = (first, second)
        if key not in seen:
            seen.add(key)
            items.append(L2RefItem(first, second))
    return items


def extract_l2_ref_tokens(ref_body: str) -> list[str]:
    seen: list[str] = []
    for item in parse_l2_ref_items(ref_body):
        for tok in item.tokens:
            if tok and tok not in seen:
                seen.append(tok)
    return seen


def render_record_ref_item(record: MemoryRecord) -> L2RefItem:
    if record.source_file:
        return L2RefItem(record.source_file.strip())
    if record.slug and record.slug != record.id:
        return L2RefItem(record.slug.strip(), record.id.strip())
    return L2RefItem(record.id.strip())


def format_l2_ref_items(items: list[L2RefItem], *, english: bool = False) -> list[str]:
    files: list[str] = []
    db_refs: list[str] = []
    seen_render: set[str] = set()
    for item in items:
        rendered = item.render()
        if rendered in seen_render:
            continue
        seen_render.add(rendered)
        if item.is_file:
            files.append(rendered)
        else:
            db_refs.append(rendered)
    lines: list[str] = []
    if english:
        if files:
            lines.append("- Linked files: " + ", ".join(files))
        if db_refs:
            lines.append('- SQLite records (read with `trimemory show "<id-or-slug>"`): ' + ", ".join(db_refs))
    else:
        if files:
            lines.append("- 关联文件：" + "、".join(files))
        if db_refs:
            lines.append('- SQLite 复盘（用 `trimemory show "<id-or-slug>"` 读取）：' + "、".join(db_refs))
    return lines


def format_l2_ref_lines(tokens: list[str]) -> list[str]:
    return format_l2_ref_items([L2RefItem(t) for t in tokens if not is_ignored_ref_token(t)])


@dataclass
class ParsedTaskGroup:
    title: str
    record_id: str
    is_active: bool
    start: int
    end: int
    narrative_body: str
    ref_body: str
    has_ref_section: bool
    workspace: str
    ref_items: list[L2RefItem]
    applicability: str = ""


TaskGroupSection = ParsedTaskGroup


_REPO_VERSION_SUFFIX_RE = re.compile(r"[-_]?v?\d+(?:\.\d+)+(?:[-_][A-Za-z0-9]+)?$", flags=re.IGNORECASE)


def strip_repo_version_suffix(name: str) -> str:
    """Strip trailing semantic version suffixes (e.g. `my-service-2.7.40` -> `my-service`)."""
    raw = (name or "").strip()
    if not raw:
        return ""
    stripped = _REPO_VERSION_SUFFIX_RE.sub("", raw).strip("-_ ")
    return stripped or raw


def clean_group_narrative(group: ParsedTaskGroup) -> str:
    """Return group narrative body with `[workspace: ...]` and `[applicability: ...]` metadata lines stripped."""
    return re.sub(
        r"(?mi)^[ \t]*(?:[-*+]\s+)?\[(?:workspace|applicability):[^\]\r\n]*\][ \t]*$",
        "",
        group.narrative_body,
    ).strip()


def parse_l1_groups(handbook: str, group_statuses: dict[str, Any] | None = None) -> list[ParsedTaskGroup]:
    statuses = group_statuses if isinstance(group_statuses, dict) else {}
    spans = _find_group_spans(handbook)
    groups: list[ParsedTaskGroup] = []
    for title, g_start, h_end, g_end in spans:
        rid = str(uuid.uuid5(uuid.NAMESPACE_URL, "task_group:" + title))
        st = statuses.get(rid)
        is_active = not (isinstance(st, dict) and st.get("is_active") == 0)
        g_body = handbook[h_end:g_end]
        ws = ""
        app = ""
        for _ls, _le, line in _iter_non_fenced_lines(g_body):
            meta_m = re.match(r"^[ \t]*(?:[-*+]\s+)?\[(workspace|applicability):\s*([^\]\r\n]*)\][ \t]*$", line, flags=re.IGNORECASE)
            if not meta_m:
                continue
            mkey = meta_m.group(1).lower()
            mval = meta_m.group(2).strip()
            if mkey == "workspace":
                ws = mval
            elif mkey == "applicability" and mval in VALID_APPLICABILITIES:
                app = mval
        ref_span = _find_ref_section_span(g_body)
        if ref_span is not None:
            r_start, r_end, sub_end = ref_span
            narrative = (g_body[:r_start] + g_body[sub_end:]).strip()
            ref_body = g_body[r_end:sub_end]
            items = parse_l2_ref_items(ref_body)
            has_ref = True
        else:
            narrative = g_body.strip()
            ref_body = ""
            items = []
            has_ref = False
        groups.append(ParsedTaskGroup(
            title=title,
            record_id=rid,
            is_active=is_active,
            start=g_start,
            end=g_end,
            narrative_body=narrative,
            ref_body=ref_body,
            has_ref_section=has_ref,
            workspace=ws,
            ref_items=items,
            applicability=app,
        ))
    return groups


def validate_l1_narratives(old: str, proposed: str, *,
                          group_statuses: dict[str, Any] | None = None,
                          revoked_groups: list[str] | set[str] = (),
                          require_all_active: bool = False) -> None:
    """Keep metadata and links from masking a cleared or catastrophically shortened body."""
    new_groups = {g.title.casefold(): g for g in parse_l1_groups(proposed)}
    revoked = {title.casefold() for title in revoked_groups}
    def narrative(group: ParsedTaskGroup) -> str:
        return re.sub(r"(?mi)^[ \t]*(?:[-*+]\s+)?\[(?:workspace|applicability):[^\]\r\n]*\][ \t]*$",
                      "", group.narrative_body).strip()
    for prior in parse_l1_groups(old, group_statuses):
        if not prior.is_active:
            continue
        current = new_groups.get(prior.title.casefold())
        if current is None:
            if require_all_active:
                raise SafetyGateError("refusing to drop active L1 Task Group: " + prior.title)
            continue
        before, after = narrative(prior), narrative(current)
        if before and (not after or (len(before) >= 120 and len(after) < len(before) * 0.5
                                    and prior.title.casefold() not in revoked)):
            raise SafetyGateError("refusing to erase or shrink L1 narrative: " + prior.title)


def _extract_new_l2_refs_from_section(rep_chunk: str, replacement: ParsedTaskGroup,
                                      existing: ParsedTaskGroup) -> list[L2RefItem]:
    """Extract L2 refs emitted inside an uneditable section that are missing from the existing group."""
    existing_auth = {item.authoritative_token for item in existing.ref_items}
    existing_all = {tok for item in existing.ref_items for tok in item.tokens if tok}
    candidates: list[L2RefItem] = list(replacement.ref_items)
    for rel_path in L0_FILE_REF_RE.findall(rep_chunk):
        candidates.append(L2RefItem(rel_path))
    for _label, raw_url_path in _FILE_URL_LINK_RE.findall(rep_chunk):
        decoded = unquote(raw_url_path.strip())
        sub_match = _L2_REL_SUBPATH_RE.search(decoded)
        if sub_match:
            candidates.append(L2RefItem(sub_match.group(1)))
    rescued: list[L2RefItem] = []
    seen_auth: set[str] = set()
    for item in candidates:
        if is_ignored_ref_token(item.primary):
            continue
        auth = item.authoritative_token
        if auth in existing_auth or auth in seen_auth:
            continue
        if not item.secondary and item.primary in existing_all:
            continue
        if item.secondary and item.secondary in existing_all:
            continue
        seen_auth.add(auth)
        rescued.append(item)
    return rescued


def merge_l1_sections(
    old: str,
    proposed: str,
    affected_titles: set[str] | None = None,
    *,
    editable_titles: set[str] | None = None,
) -> str:
    """Replace editable groups in place, preserving uneditable prose and rescuing new L2 links."""
    if not proposed.strip():
        return old
    updates = parse_l1_groups(proposed)
    if not updates:
        return old if parse_l1_groups(old) else proposed
    groups = parse_l1_groups(old)
    by_title = {g.title.casefold(): g for g in updates}
    if len(by_title) != len(updates):
        raise SafetyGateError("duplicate L1 Task Group in consolidation output")
    if not groups:
        joined = "\n\n".join(proposed[g.start:g.end].rstrip("\r\n") for g in updates) + "\n"
        if not old:
            return joined
        sep = "" if old.endswith("\n\n") else ("\n" if old.endswith("\n") else "\n\n")
        return old + sep + joined
    editable = {t.casefold() for t in (affected_titles if editable_titles is None else editable_titles) or ()}
    out: list[str] = []
    rescued_by_group: dict[str, list[L2RefItem]] = {}
    cursor = 0
    for group in groups:
        out.append(old[cursor:group.start])
        orig_chunk = old[group.start:group.end]
        replacement = by_title.pop(group.title.casefold(), None)
        if replacement is not None and group.title.casefold() in editable:
            chunk = proposed[replacement.start:replacement.end]
            orig_trailing = orig_chunk[len(orig_chunk.rstrip("\r\n")):]
            if group.end < len(old) and "\n" not in orig_trailing:
                orig_trailing += "\n\n"
            elif not orig_trailing:
                orig_trailing = "\n"
            # Stable title spelling also preserves UUID-based archive metadata.
            old_heading = orig_chunk.partition("\n")[0]
            body_after_heading = chunk.partition("\n")[2].rstrip("\r\n")
            chunk = old_heading + ("\n" + body_after_heading if body_after_heading else "") + orig_trailing
            out.append(chunk)
        else:
            out.append(orig_chunk)
            if replacement is not None:
                rescued = _extract_new_l2_refs_from_section(
                    proposed[replacement.start:replacement.end], replacement, group
                )
                if rescued:
                    rescued_by_group[group.title] = rescued
        cursor = group.end
    out.append(old[cursor:])
    result = "".join(out)
    for group in updates:
        if group.title.casefold() in by_title:
            addition = proposed[group.start:group.end].rstrip("\r\n") + "\n"
            if not result:
                result = addition
            else:
                sep = "" if result.endswith("\n\n") else ("\n" if result.endswith("\n") else "\n\n")
                result += sep + addition
    if rescued_by_group:
        result = append_items_to_group_refs(result, rescued_by_group)
    return result


def merge_and_validate_compact_group(
    old_handbook: str,
    proposed: str,
    target_title: str,
    *,
    group_statuses: dict[str, Any] | None = None,
    retired_ref_tokens: set[str] | None = None,
    repoint_map: dict[str, L2RefItem] | None = None,
) -> tuple[str, list[str], bool]:
    """Replace one oversized active Task Group with 1..N compacted/split sections while freezing all other bytes."""
    target_key = (target_title or "").strip().casefold()
    if not target_key:
        raise ValueError("compact_group title must not be empty")
    old_groups = parse_l1_groups(old_handbook, group_statuses)
    target_group = next((g for g in old_groups if g.is_active and g.title.casefold() == target_key), None)
    if target_group is None:
        raise ValueError("Active Task Group not found: " + target_title.strip())

    other_titles = {g.title.casefold() for g in old_groups if g.title.casefold() != target_key}
    proposed_groups = parse_l1_groups(proposed)
    sub_groups = [g for g in proposed_groups if g.title.casefold() not in other_titles]
    if not sub_groups:
        raise SafetyGateError("compact_group produced no replacement sections for: " + target_group.title)
    seen_sub_titles: set[str] = set()
    for sg in sub_groups:
        sk = sg.title.casefold()
        if sk in seen_sub_titles:
            raise SafetyGateError("duplicate Task Group title in compact_group output: " + sg.title)
        seen_sub_titles.add(sk)

    orig_narr = clean_group_narrative(target_group)
    orig_len = len(orig_narr)
    sub_lengths: list[int] = []
    for sg in sub_groups:
        slen = len(clean_group_narrative(sg))
        if slen < 200:
            raise SafetyGateError(
                f"compact_group replacement section too short ({slen} < 200 chars): {sg.title}"
            )
        sub_lengths.append(slen)
    total_sub_len = sum(sub_lengths)
    if orig_len > 0 and total_sub_len < orig_len * 0.3:
        raise SafetyGateError(
            f"compact_group total narrative shrank below 30% ({total_sub_len} < {orig_len * 0.3:.0f} chars): "
            f"{target_group.title}"
        )

    retired = set(retired_ref_tokens or ())
    repoints = dict(repoint_map or {})
    required_items: list[L2RefItem] = []
    seen_req: set[str] = set()
    for item in target_group.ref_items:
        auth = item.authoritative_token
        if auth in retired:
            rep = repoints.get(auth)
            if rep is not None and rep.authoritative_token not in seen_req:
                required_items.append(rep)
                seen_req.add(rep.authoritative_token)
            continue
        if auth not in seen_req:
            required_items.append(item)
            seen_req.add(auth)

    present_auth = {it.authoritative_token for sg in sub_groups for it in sg.ref_items}
    present_all = {tok for sg in sub_groups for it in sg.ref_items for tok in it.tokens if tok}
    missing_refs = [
        it.render()
        for it in required_items
        if it.authoritative_token not in present_auth
        and (bool(it.secondary) or it.primary not in present_all)
    ]
    if missing_refs:
        raise SafetyGateError(
            f"compact_group dropped active L2 references from {target_group.title}: " + ", ".join(missing_refs)
        )

    rendered_chunks: list[str] = []
    is_same_single = len(sub_groups) == 1 and sub_groups[0].title.casefold() == target_key
    orig_chunk = old_handbook[target_group.start:target_group.end]
    orig_heading = orig_chunk.partition("\n")[0]

    for sg in sub_groups:
        raw_chunk = proposed[sg.start:sg.end].rstrip("\r\n")
        heading_line, _, body_after = raw_chunk.partition("\n")
        if is_same_single:
            heading_line = orig_heading
        missing_meta: list[str] = []
        if target_group.workspace and not sg.workspace:
            missing_meta.append(f"[workspace: {target_group.workspace}]")
        if target_group.applicability in ("agy_only", "codex_only") and not sg.applicability:
            missing_meta.append(f"[applicability: {target_group.applicability}]")
        if missing_meta:
            body_after = "\n".join(missing_meta) + "\n" + body_after.lstrip("\n")
        rendered_chunks.append(heading_line + ("\n" + body_after if body_after else ""))

    orig_trailing = orig_chunk[len(orig_chunk.rstrip("\r\n")):]
    if target_group.end < len(old_handbook) and "\n" not in orig_trailing:
        orig_trailing += "\n\n"
    elif not orig_trailing:
        orig_trailing = "\n"

    replacement_block = "\n\n".join(rendered_chunks) + orig_trailing
    merged = old_handbook[:target_group.start] + replacement_block + old_handbook[target_group.end:]
    new_titles = [target_group.title if is_same_single else sg.title for sg in sub_groups]
    is_split_renamed = target_key not in {t.casefold() for t in new_titles}
    return merged, new_titles, is_split_renamed


def repoint_l0_group_references(
    l0_markdown: str,
    old_title: str,
    new_titles: list[str],
    applicability: str = "",
) -> str:
    """Update L0 What's in Memory `# Task Group: <old_title>` references when a group splits into new titles."""
    clean_new = list(dict.fromkeys(t.strip() for t in new_titles if t and t.strip()))
    if not l0_markdown.strip() or not old_title.strip() or not clean_new:
        return l0_markdown
    old_key = old_title.strip().casefold()
    old_kept = old_key in {t.casefold() for t in clean_new}
    if old_kept and len(clean_new) == 1:
        return l0_markdown
    existing_l0_titles = {
        (m.group(1) or "").strip().casefold()
        for m in L0_GROUP_REF_RE.finditer(l0_markdown)
    }
    if old_kept:
        emit_titles = [
            t for t in clean_new
            if t.casefold() == old_key or t.casefold() not in existing_l0_titles
        ]
        if len(emit_titles) <= 1:
            return l0_markdown
    else:
        missing_new = [t for t in clean_new if t.casefold() not in existing_l0_titles]
        emit_titles = missing_new if missing_new else clean_new

    def _repl(match: re.Match[str]) -> str:
        matched_title = (match.group(1) or "").strip()
        if matched_title.casefold() != old_key:
            return match.group(0)
        ann = (match.group(2) or "").strip() or (applicability if applicability in ("agy_only", "codex_only") else "")
        suffix = f"（`{ann}`）" if ann in ("agy_only", "codex_only") else ""
        return "、".join(f"`# Task Group: {title}`{suffix}" for title in emit_titles)

    return L0_GROUP_REF_RE.sub(_repl, l0_markdown)


def parse_l0_workspace_group_hints(l0_markdown: str) -> dict[str, list[str]]:
    """Map normalized L1 Task Group titles (casefold) to workspace hints declared in L0 What's in Memory."""
    hints: dict[str, list[str]] = {}
    sub_matches = list(re.finditer(r"(?m)^###[ \t]+([^\r\n]+)\r?$", l0_markdown))
    for idx, sub in enumerate(sub_matches):
        heading = sub.group(1).strip()
        wm = re.match(r"^.+?\(\s*[`'\"]?(/[^`'\")\s]+)[`'\"]?\s*\)\s*$", heading)
        if not wm:
            continue
        ws = norm_workspace(wm.group(1))
        end = sub_matches[idx + 1].start() if idx + 1 < len(sub_matches) else len(l0_markdown)
        chunk = l0_markdown[sub.end():end]
        raw_titles: list[str] = []
        for gm in L0_GROUP_REF_RE.finditer(chunk):
            g_title = gm.group(1).strip().casefold()
            if g_title and g_title not in raw_titles:
                raw_titles.append(g_title)
        if not raw_titles:
            continue
        target_titles = raw_titles
        if len(raw_titles) >= 2:
            leaf_base = strip_repo_version_suffix(Path(ws).name)
            leaf_key = _alnum_key(leaf_base)
            if len(leaf_key) >= 3:
                leaf_matched = [t for t in raw_titles if leaf_key in _alnum_key(t)]
                # When a subsection bundles a specific repo alongside unrelated domain groups,
                # bind the repo path only to groups naming that repo; keep shared parent roots intact.
                if leaf_matched:
                    target_titles = leaf_matched
        for g_title in target_titles:
            bucket = hints.setdefault(g_title, [])
            if ws not in bucket:
                bucket.append(ws)
    return hints


def parse_l0_applicability_hints(l0_markdown: str) -> dict[str, str]:
    """Extract inline ``(`agy_only`)`` / ``(`codex_only`)`` group annotations from L0 What's in Memory."""
    app_hints: dict[str, str] = {}
    for gm in L0_GROUP_REF_RE.finditer(l0_markdown):
        g_title = gm.group(1).strip().casefold()
        ann = (gm.group(2) or "").strip()
        if ann in ("agy_only", "codex_only"):
            app_hints[g_title] = ann
    return app_hints


def match_task_group_for_record(
    record: MemoryRecord,
    active_groups: list[ParsedTaskGroup],
    l0_ws_hints: dict[str, list[str]] | None = None,
    l0_app_hints: dict[str, str] | None = None,
) -> str | None:
    """Deterministically resolve a unique active & applicability-compatible Task Group title, or None."""
    rec_ws = norm_workspace(record.workspace)
    if not rec_ws or not active_groups:
        return None
    hints = l0_ws_hints or {}
    app_hints = l0_app_hints or {}
    explicit_exact_matches: list[ParsedTaskGroup] = []
    exact_matches: list[ParsedTaskGroup] = []
    ancestor_matches: list[tuple[int, int, ParsedTaskGroup]] = []  # (prefix_len, is_explicit, group)

    home_norm = norm_workspace(str(Path.home()))
    broad_roots = {"/", home_norm}
    incompatible_ws_claim = False

    for group in active_groups:
        explicit_ws = norm_workspace(group.workspace) if group.workspace else ""
        candidate_workspaces: list[str] = []
        if explicit_ws:
            candidate_workspaces.append(explicit_ws)
        for h_ws in hints.get(group.title.casefold(), []):
            nh_ws = norm_workspace(h_ws)
            if nh_ws and nh_ws not in candidate_workspaces:
                candidate_workspaces.append(nh_ws)
        eff_group_app = group.applicability or app_hints.get(group.title.casefold(), "") or "universal"
        if not applicability_compatible(record.applicability, eff_group_app):
            if any(g_ws not in broad_roots and same_or_subpath(rec_ws, g_ws) for g_ws in candidate_workspaces):
                incompatible_ws_claim = True
            continue
        if explicit_ws and explicit_ws == rec_ws:
            explicit_exact_matches.append(group)
            exact_matches.append(group)
            continue
        best_exact = False
        best_prefix_len = -1
        best_is_explicit = 0
        for g_ws in candidate_workspaces:
            if g_ws == rec_ws:
                best_exact = True
            elif same_or_subpath(rec_ws, g_ws):
                is_exp = 1 if (explicit_ws and g_ws == explicit_ws) else 0
                if (len(g_ws), is_exp) > (best_prefix_len, best_is_explicit):
                    best_prefix_len = len(g_ws)
                    best_is_explicit = is_exp
        if best_exact:
            exact_matches.append(group)
        elif best_prefix_len >= 0:
            ancestor_matches.append((best_prefix_len, best_is_explicit, group))

    def _disambiguate_by_repo_name(
        candidates: list[ParsedTaskGroup], *, require_name_match: bool = False
    ) -> str | None:
        if len(candidates) == 1 and not require_name_match:
            return candidates[0].title
        repo_leaf = Path(rec_ws).name
        base_leaf = strip_repo_version_suffix(repo_leaf)
        for leaf_variant in dict.fromkeys((repo_leaf, base_leaf)):
            leaf_key = _alnum_key(leaf_variant)
            if len(leaf_key) < 3:
                continue
            raw_hits = [g for g in candidates if leaf_variant.casefold() in g.title.casefold()]
            if len(raw_hits) == 1:
                return raw_hits[0].title
            norm_hits = [g for g in candidates if leaf_key in _alnum_key(g.title)]
            if len(norm_hits) == 1:
                return norm_hits[0].title
        return None

    if explicit_exact_matches:
        routed = _disambiguate_by_repo_name(explicit_exact_matches, require_name_match=(rec_ws in broad_roots))
        if routed is not None:
            return routed

    if exact_matches:
        routed = _disambiguate_by_repo_name(exact_matches, require_name_match=(rec_ws in broad_roots))
        if routed is not None:
            return routed

    if ancestor_matches:
        max_len = max(length for length, _, _ in ancestor_matches)
        at_max = [(is_exp, g) for length, is_exp, g in ancestor_matches if length == max_len]
        exp_at_max = [g for is_exp, g in at_max if is_exp]
        narrowest = exp_at_max if exp_at_max else [g for _, g in at_max]
        if len(narrowest) == 1:
            matched_ws = [
                ws
                for ws in ([norm_workspace(narrowest[0].workspace)] + hints.get(narrowest[0].title.casefold(), []))
                if ws and same_or_subpath(rec_ws, ws) and len(ws) == max_len
            ]
            if matched_ws and all(ws in broad_roots for ws in matched_ws):
                routed = _disambiguate_by_repo_name(narrowest, require_name_match=True)
                if routed is not None:
                    return routed
            else:
                return narrowest[0].title
        else:
            routed = _disambiguate_by_repo_name(narrowest, require_name_match=True)
            if routed is not None:
                return routed

    if incompatible_ws_claim:
        return None
    return _topic_corroborated_match(record, active_groups, l0_ws_hints, l0_app_hints)


_TOPIC_STOP_WORDS = frozenset("""
rollout rollouts note notes runbook runbooks skill skills summary summaries
upgrade check fix audit review update settings setting model models daily version
main doc docs code workspace new chat availability remote config configuration
test tests testing verified verification validate validation maintenance local
readonly read only tool tools task group project core merge branch commit
and or for with the from into to of in on by at a an is as no not all
md json jsonl log logs txt user assistant agent agents session sessions
record records id slug file files source title helper diagnostics diagnosis
documents desktop home users tmp automation automated cleanup mechanism
""".split())
_ZH_TOPIC_STOP_RE = re.compile(
    "自动化任务|工作目录|工作空间|工作区|客户端|自动化|多实例|双账号|单账号|"
    "配置|设置|模型|维护|修复|机制|清理|优化|更新|升级|检查|审查|诊断|排查|"
    "核验|验证|约定|环境|任务|项目|目录|文档|本地|远程|可用性|通用|核心|架构|"
    "代理|参数|服务|专属|章节|孤岛|以及|相关|与|及|和|的"
)
_DATED_STEM_RE = re.compile(r"^\d{4}-?\d{2}-?\d{2}(?:T?\d{2}(?:[-:]?\d{2}){1,2})?[-_]")
_ZH_ONLY_RE = re.compile(r"^[\u4e00-\u9fff]+$")
_ASCII_ALNUM_RE = re.compile(r"^[a-z0-9]+$")


def _ref_topic_stem(token: str) -> str:
    path = Path(token)
    stem = path.parent.name if path.name == "SKILL.md" else path.stem
    undated, count = _DATED_STEM_RE.subn("", stem, count=1)
    if count:
        # Timestamped rollouts carry a four-character short hash, unlike ordinary slugs.
        undated = re.sub(r"^(?=[A-Za-z0-9]{4}[-_])(?=[A-Za-z0-9]*[A-Z0-9])[A-Za-z0-9]{4}[-_]", "", undated)
    return undated


def _topic_tokens(*texts: str) -> set[str]:
    text = " ".join(texts)
    tokens = {
        token for token in re.findall(r"[a-z0-9]+", text.casefold())
        if len(token) >= 3 and any("a" <= ch <= "z" for ch in token) and token not in _TOPIC_STOP_WORDS
    }
    for phrase in re.findall(r"[\u4e00-\u9fff]{2,}", _ZH_TOPIC_STOP_RE.sub(" ", text)):
        # Han text has no spaces between words; short phrases also match within longer names.
        tokens.add(phrase)
        tokens.update(phrase[i:i + size] for size in range(2, min(4, len(phrase)) + 1)
                      for i in range(len(phrase) - size + 1))
    return tokens


def _group_topic_metrics(
    record: MemoryRecord,
    groups: list[ParsedTaskGroup],
    l0_ws_hints: dict[str, list[str]] | None = None,
) -> dict[str, tuple[int, int]]:
    """Return `{group.title: (deinflated_weighted_score, distinct_concept_hits)}`."""
    record_tokens = _topic_tokens(
        record.slug, record.title, *record.tags, _ref_topic_stem(record.source_file or "")
    )
    if not record_tokens:
        return {}
    hints = l0_ws_hints or {}
    metrics: dict[str, tuple[int, int]] = {}
    for group in groups:
        workspaces = [group.workspace, *hints.get(group.title.casefold(), [])]
        ws_leaves = []
        for ws in workspaces:
            if ws:
                raw_leaf = Path(ws).name
                ws_leaves.append(raw_leaf)
                stripped = strip_repo_version_suffix(raw_leaf)
                if stripped != raw_leaf:
                    ws_leaves.append(stripped)
        domain_tokens = _topic_tokens(
            group.title,
            *ws_leaves,
            *(_ref_topic_stem(item.primary) for item in group.ref_items),
        )
        primary_entities = {
            tok
            for tok in _topic_tokens(group.title, *ws_leaves)
            if len(tok) >= 4 and _ASCII_ALNUM_RE.fullmatch(tok) and any("a" <= ch <= "z" for ch in tok)
        }
        raw_hits = record_tokens & domain_tokens
        if not raw_hits:
            metrics[group.title] = (0, 0)
            continue
        zh_hits = {tok for tok in raw_hits if _ZH_ONLY_RE.fullmatch(tok)}
        other_hits = raw_hits - zh_hits
        # Eliminate sliding-window n-gram inflation: drop shorter Han substrings covered by a longer matched phrase.
        dedup_zh = {
            tok for tok in zh_hits
            if not any(len(longer) > len(tok) and tok in longer for longer in zh_hits)
        }
        distinct_hits = len(dedup_zh) + len(other_hits)
        score = sum(2 if len(tok) >= 4 else 1 for tok in dedup_zh) + sum(
            2 if tok in primary_entities else 1 for tok in other_hits
        )
        metrics[group.title] = (score, distinct_hits)
    return metrics


def _group_topic_scores(
    record: MemoryRecord,
    groups: list[ParsedTaskGroup],
    l0_ws_hints: dict[str, list[str]] | None = None,
) -> dict[str, int]:
    return {title: pair[0] for title, pair in _group_topic_metrics(record, groups, l0_ws_hints).items()}


def _topic_corroborated_match(
    record: MemoryRecord,
    active_groups: list[ParsedTaskGroup],
    l0_ws_hints: dict[str, list[str]] | None = None,
    l0_app_hints: dict[str, str] | None = None,
) -> str | None:
    """Resolve a chapter via strong unique topic overlap or unique basename+topic corroboration."""
    metrics = _group_topic_metrics(record, active_groups, l0_ws_hints)
    if not metrics:
        return None
    scores = {title: pair[0] for title, pair in metrics.items()}
    max_all = max(scores.values())
    if max_all <= 0:
        return None
    hints = l0_ws_hints or {}
    app_hints = l0_app_hints or {}
    compatible = [
        group for group in active_groups
        if applicability_compatible(
            record.applicability,
            group.applicability or app_hints.get(group.title.casefold(), "") or "universal",
        )
    ]
    if not compatible:
        return None

    rec_ws = norm_workspace(record.workspace)
    rec_leaf = strip_repo_version_suffix(Path(rec_ws).name) if rec_ws else ""
    rec_leaf_key = _alnum_key(rec_leaf) if rec_leaf else ""
    if len(rec_leaf_key) >= 3:
        basename_hits = []
        for group in compatible:
            if scores.get(group.title, 0) < max_all:
                continue
            workspaces = [group.workspace, *hints.get(group.title.casefold(), [])]
            if (
                any(
                    _alnum_key(strip_repo_version_suffix(Path(ws).name)) == rec_leaf_key
                    or _alnum_key(Path(ws).name) == _alnum_key(Path(rec_ws).name)
                    for ws in workspaces
                    if ws
                )
                or rec_leaf_key in _alnum_key(group.title)
            ):
                basename_hits.append(group)
        if len(basename_hits) == 1:
            return basename_hits[0].title

    if max_all >= 2:
        top_all = [g for g in active_groups if scores.get(g.title, 0) == max_all]
        if len(top_all) == 1 and top_all[0] in compatible:
            _, distinct_hits = metrics.get(top_all[0].title, (0, 0))
            if distinct_hits >= 2:
                return top_all[0].title
    return None


def match_unscoped_task_group(
    record: MemoryRecord,
    active_groups: list[TaskGroupSection],
    l0_ws_hints: dict[str, list[str]] | None = None,
    l0_app_hints: dict[str, str] | None = None,
) -> tuple[str | None, int, int]:
    """High-confidence topic routing for unscoped (`workspace == ""`) records.

    Returns `(group_title, best_score, runner_up_score)` only when `best_score >= 4`,
    `best_score - runner_up_score >= 2`, unique top scorer, and applicability-compatible.
    """
    groups = [g for g in active_groups if g.is_active]
    if not groups:
        return None, 0, 0
    metrics = _group_topic_metrics(record, groups, l0_ws_hints)
    if not metrics:
        return None, 0, 0
    scores = {title: pair[0] for title, pair in metrics.items()}
    ranked = sorted(scores.values(), reverse=True)
    best_score = ranked[0] if ranked else 0
    runner_up_score = ranked[1] if len(ranked) > 1 else 0
    if best_score < 4 or (best_score - runner_up_score) < 2:
        return None, best_score, runner_up_score

    app_hints = l0_app_hints or {}
    top_groups = [g for g in groups if scores.get(g.title, 0) == best_score]
    if len(top_groups) != 1:
        return None, best_score, runner_up_score
    chosen = top_groups[0]
    eff_app = chosen.applicability or app_hints.get(chosen.title.casefold(), "") or "universal"
    if not applicability_compatible(record.applicability, eff_app):
        return None, best_score, runner_up_score
    return chosen.title, best_score, runner_up_score


def match_task_group_for_auto_attach(
    record: MemoryRecord,
    active_groups: list[ParsedTaskGroup],
    l0_ws_hints: dict[str, list[str]] | None = None,
    l0_app_hints: dict[str, str] | None = None,
) -> str | None:
    """Require topic corroboration for workspace routing; never reroute incidental cwd chatter."""
    groups = [g for g in active_groups if g.is_active]
    candidate = match_task_group_for_record(record, groups, l0_ws_hints, l0_app_hints)
    if not candidate:
        return None
    scores = _group_topic_scores(record, groups, l0_ws_hints)
    score = scores.get(candidate, 0)
    return candidate if score > 0 and score == max(scores.values()) else None


def append_rules_to_group_narratives(handbook: str, additions: dict[str, list[str]]) -> str:
    """Insert demoted rules before references, preserving all untouched chunks."""
    from .rules import bullet_key
    for group in reversed(parse_l1_groups(handbook)):
        rules = additions.get(group.title, [])
        if not rules:
            continue
        present = bullet_key(group.narrative_body)
        pending = []
        for rule in rules:
            key = bullet_key(rule)
            if key and key not in present:
                pending.append("- " + rule.rstrip())
                present += " " + key
        if not pending:
            continue
        chunk = handbook[group.start:group.end]
        ref_span = _find_ref_section_span(chunk)
        offset = ref_span[0] if ref_span is not None else len(chunk)
        chunk = chunk[:offset].rstrip() + "\n\n" + "\n".join(pending) + "\n\n" + chunk[offset:]
        handbook = handbook[:group.start] + chunk + handbook[group.end:]
    return handbook


def _ref_bucket(item: L2RefItem) -> str:
    if not item.is_file:
        return "db_ref"
    return "runbook" if item.primary.startswith("runbooks/") else "disk_doc"


def _append_ref_buckets(ref_body: str, wanted: list[L2RefItem], *, default_english: bool = False) -> str:
    existing_items = parse_l2_ref_items(ref_body)
    existing_auth = {item.authoritative_token for item in existing_items}
    existing_all = {token for item in existing_items for token in item.tokens}
    buckets: dict[str, list[L2RefItem]] = {"runbook": [], "disk_doc": [], "db_ref": []}
    for item in wanted:
        if item.authoritative_token in existing_auth or (not item.secondary and item.primary in existing_all):
            continue
        buckets[_ref_bucket(item)].append(item)
        existing_auth.add(item.authoritative_token)
        existing_all.update(item.tokens)
    if not any(buckets.values()):
        return ref_body

    prefixes = {
        "runbook": re.compile(r"^(\s*[-*+]\s+)(核心手册|核心 L2 手册|运维手册|Runbooks?)[：:]"),
        "disk_doc": re.compile(r"^(\s*[-*+]\s+)(笔记与磁盘复盘|磁盘复盘|关联文件|Notes & rollouts|Rollouts|Linked files)[：:]"),
        "db_ref": re.compile(r"^\s*[-*+]\s+(?:SQLite 复盘|SQLite records)(?:[（(].*?[）)])?[：:]"),
    }
    has_zh_label = bool(re.search(
        r"^\s*[-*+]\s+(?:核心手册|核心 L2 手册|运维手册|笔记与磁盘复盘|磁盘复盘|关联文件|SQLite 复盘)",
        ref_body,
        re.M,
    ))
    has_en_label = bool(re.search(
        r"^\s*[-*+]\s+(?:Runbooks?|Notes & rollouts|Rollouts|Linked files|SQLite records)\b",
        ref_body,
        re.M,
    ))
    is_english = has_en_label or (default_english and not has_zh_label)
    lines = ref_body.splitlines(keepends=True)
    for i, line in enumerate(lines):
        for kind, items in buckets.items():
            if not items or not prefixes[kind].match(line):
                continue
            end = line[len(line.rstrip("\r\n")):]
            body = line.rstrip("\r\n").rstrip()
            label_prefix = re.split(r"[：:]", body, maxsplit=1)[0]
            line_english = (
                not bool(re.search(r"[\u4e00-\u9fff]", label_prefix))
                and "：" not in body.split("`", 1)[0]
            )
            if not line_english and kind == "disk_doc" and any(item.primary.startswith("notes/") for item in items):
                body = re.sub(r"^(\s*[-*+]\s+)磁盘复盘(?=[：:])", r"\1笔记与磁盘复盘", body)
            joiner = ", " if line_english else "、"
            if body.endswith(("：", ":")):
                separator = " " if line_english else ""
            else:
                separator = joiner
            lines[i] = body + separator + joiner.join(item.render() for item in items) + end
            buckets[kind] = []
            break
    result = "".join(lines)
    trailing = result[len(result.rstrip()):]
    for kind, items in buckets.items():
        if not items:
            continue
        if is_english:
            if kind == "runbook":
                label = "Runbooks"
            elif kind == "disk_doc":
                label = "Notes & rollouts" if any(item.primary.startswith("notes/") for item in items) else "Linked files"
            else:
                label = 'SQLite records (read with `trimemory show "<id-or-slug>"`)'
            result = result.rstrip() + "\n- " + label + ": " + ", ".join(item.render() for item in items) + (trailing or "\n")
        else:
            if kind == "runbook":
                label = "核心手册"
            elif kind == "disk_doc":
                label = "笔记与磁盘复盘" if any(item.primary.startswith("notes/") for item in items) else "磁盘复盘"
            else:
                label = 'SQLite 复盘（用 `trimemory show "<id-or-slug>"` 读取）'
            result = result.rstrip() + "\n- " + label + "：" + "、".join(item.render() for item in items) + (trailing or "\n")
    return result


def append_items_to_group_refs(handbook: str, additions_by_group: dict[str, list[L2RefItem]]) -> str:
    """Append missing L2RefItems into target `# Task Group:` sections while preserving all non-group content."""
    normalized_targets = {k.strip().casefold(): v for k, v in additions_by_group.items() if v}
    if not normalized_targets:
        return handbook
    spans = _find_group_spans(handbook)
    if not spans:
        return handbook
    prefer_en_new = bool(
        re.search(r"(?im)^##\s+Linked\s+L2\s+Records\s*$", handbook)
        and not re.search(r"(?m)^##\s+关联\s*L2\s*档案\s*$", handbook)
    )
    out: list[str] = []
    cursor = 0
    for title, g_start, _h_end, g_end in spans:
        out.append(handbook[cursor:g_start])
        chunk = handbook[g_start:g_end]
        wanted = normalized_targets.get(title.casefold())
        if wanted:
            trailing = chunk[len(chunk.rstrip()):] or "\n"
            ref_span = _find_ref_section_span(chunk)
            if ref_span is not None:
                r_start, r_end, sub_end = ref_span
                ref_english = "linked l2 records" in chunk[r_start:r_end].casefold()
                ref_body = _append_ref_buckets(chunk[r_end:sub_end], wanted, default_english=ref_english)
                chunk = chunk[:r_end] + ref_body + chunk[sub_end:]
            else:
                extra = _append_ref_buckets("\n", wanted, default_english=prefer_en_new)
                if extra.strip():
                    heading = "## Linked L2 Records" if prefer_en_new else "## 关联 L2 档案"
                    chunk = chunk.rstrip() + f"\n\n{heading}" + extra.rstrip() + trailing
        out.append(chunk)
        cursor = g_end
    out.append(handbook[cursor:])
    return "".join(out)


def prune_or_repoint_l1_refs(
    handbook: str,
    *,
    invalid_by_group: dict[str, set[str]] | None = None,
    global_invalid: set[str] | None = None,
    repoint_by_group: dict[str, dict[str, L2RefItem]] | None = None,
    repoint_map: dict[str, L2RefItem] | None = None,
    group_statuses: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, str]], list[dict[str, str]]]:
    """Remove dangling/inactive refs or repoint them in active `# Task Group:` sections without dropping non-group sections."""
    per_group = {k.strip().casefold(): set(v) for k, v in (invalid_by_group or {}).items() if v}
    shared_invalid = set(global_invalid or set())
    per_group_repoints = {k.strip().casefold(): dict(v) for k, v in (repoint_by_group or {}).items() if v}
    shared_repoints = dict(repoint_map or {})
    if not per_group and not shared_invalid:
        return handbook, [], []

    statuses = group_statuses if isinstance(group_statuses, dict) else {}
    spans = _find_group_spans(handbook)
    if not spans:
        return handbook, [], []

    removed: list[dict[str, str]] = []
    repointed: list[dict[str, str]] = []
    out: list[str] = []
    cursor = 0

    for title, g_start, _h_end, g_end in spans:
        out.append(handbook[cursor:g_start])
        rid = str(uuid.uuid5(uuid.NAMESPACE_URL, "task_group:" + title))
        st = statuses.get(rid)
        is_active = not (isinstance(st, dict) and st.get("is_active") == 0)
        chunk = handbook[g_start:g_end]
        cursor = g_end
        bad_tokens = shared_invalid | per_group.get(title.casefold(), set())
        group_repoints = {**shared_repoints, **per_group_repoints.get(title.casefold(), {})}
        if not is_active or not bad_tokens:
            out.append(chunk)
            continue
        ref_span = _find_ref_section_span(chunk)
        if ref_span is None:
            out.append(chunk)
            continue
        _r_start, r_end, sub_end = ref_span
        ref_body = chunk[r_end:sub_end]
        sec_items = parse_l2_ref_items(ref_body)
        if not any(it.authoritative_token in bad_tokens for it in sec_items):
            out.append(chunk)
            continue

        existing_auth = {it.authoritative_token for it in sec_items if it.authoritative_token not in bad_tokens}
        new_lines: list[str] = []
        for line in ref_body.splitlines():
            line_items = parse_l2_ref_items(line)
            if not any(it.authoritative_token in bad_tokens for it in line_items):
                new_lines.append(line)
                continue

            def _replace_unit(m: re.Match[str]) -> str:
                first = (m.group(1) or "").strip()
                second = (m.group(2) or "").strip()
                if is_ignored_ref_token(first):
                    return m.group(0)
                if second and is_ignored_ref_token(second):
                    second = ""
                item = L2RefItem(first, second)
                auth_tok = item.authoritative_token
                if auth_tok not in bad_tokens:
                    return m.group(0)
                target = group_repoints.get(auth_tok)
                if target is not None and target.authoritative_token not in existing_auth:
                    existing_auth.add(target.authoritative_token)
                    repointed.append({"group": title, "old": m.group(0), "new": target.render()})
                    return target.render()
                removed.append({"group": title, "ref": m.group(0)})
                return ""

            updated_line = REF_UNIT_RE.sub(_replace_unit, line)
            updated_line = re.sub(r"(?:[、,，]\s*){2,}", "、", updated_line)
            updated_line = re.sub(r"([：:])\s*[、,，]\s*", r"\1", updated_line)
            updated_line = re.sub(r"^[ \t]*([-*+][ \t]+)[、,，]\s*", r"\1", updated_line)
            updated_line = re.sub(r"\s*[、,，]\s*$", "", updated_line).rstrip()
            if line_items and not parse_l2_ref_items(updated_line):
                continue
            new_lines.append(updated_line)

        rebuilt_ref = ("\n" + "\n".join(l for l in new_lines).strip() + "\n") if any(l.strip() for l in new_lines) else "\n"
        trailing = chunk[len(chunk.rstrip()):] or "\n"
        after_sub = chunk[sub_end:]
        if after_sub.strip():
            chunk = chunk[:r_end] + rebuilt_ref.rstrip("\n") + "\n\n" + after_sub.lstrip("\n")
        else:
            chunk = chunk[:r_end] + rebuilt_ref.rstrip("\n") + trailing
        out.append(chunk)

    out.append(handbook[cursor:])
    return "".join(out), removed, repointed

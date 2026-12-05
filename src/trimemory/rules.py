from __future__ import annotations

import json
import re
from pathlib import Path

from .models import MANAGED_BLOCK_BEGIN, MANAGED_BLOCK_END, MemoryRecord


_MD_ESCAPE_RE = re.compile(r"\\+([\\`*_{}\[\]()#+\-.!|~>\"'/])")


def bullet_key(text: str) -> str:
    return " ".join(re.sub(r"^[ \t]*[-*+][ \t]+", "", text).split()).casefold()


def unescape_markdown_rule(text: str) -> str:
    """Strip redundant Markdown punctuation backslash escapes while preserving regex escapes like \\d."""
    prev = text
    while True:
        cur = _MD_ESCAPE_RE.sub(r"\1", prev)
        if cur == prev:
            return cur
        prev = cur


def loose_bullet_key(line: str) -> str:
    """Normalize bullet whitespace/case and strip Markdown backslash punctuation escapes."""
    return bullet_key(unescape_markdown_rule(line))


def _escape_noise_count(text: str) -> int:
    return len(_MD_ESCAPE_RE.findall(text))


def prefer_clean_rule_variant(first: str, second: str) -> str:
    """Prefer the variant with fewer redundant Markdown backslash escapes."""
    if _escape_noise_count(second) < _escape_noise_count(first):
        return second
    return first


def _extract_target_static_rules(target: str) -> list[str]:
    """Read host-owned bullets from one file, skipping managed block and fences."""
    try:
        text = Path(target).expanduser().read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    managed_re = re.escape(MANAGED_BLOCK_BEGIN) + r".*?(?:" + re.escape(MANAGED_BLOCK_END) + r"|\Z)"
    text = re.sub(managed_re, "", text, flags=re.S)
    lines: list[str] = []
    fence = ""
    for line in text.splitlines():
        marker = re.match(r"^[ \t]*(`{3,}|~{3,})(.*)$", line)
        if marker:
            token, info = marker.group(1), marker.group(2)
            if not fence:
                if token[0] == "~" or "`" not in info:
                    fence = token
                    lines.append("")
                    continue
            elif token[0] == fence[0] and len(token) >= len(fence) and not info.strip():
                fence = ""
                lines.append("")
                continue
        if not fence:
            lines.append(line)
    result: list[str] = []
    current: list[str] = []
    current_indent = 0
    for line in lines + ["# end"]:
        match = re.match(r"^[ \t]*[-*][ \t]+(.+)", line)
        indent = len(line) - len(line.lstrip())
        if match or (line.strip() and (re.match(r"^\s*#", line) or indent <= current_indent)):
            if current:
                result.append("\n".join(current).rstrip())
                current = []
        if match:
            current = [match.group(1).strip()]
            current_indent = indent
        elif current:
            current.append(line.strip())
    return result


def extract_static_host_rules(targets: list[str] | tuple[str, ...]) -> list[str]:
    """Read host-owned bullets, excluding managed memory and fenced examples."""
    result: list[str] = []
    for target in targets:
        result.extend(_extract_target_static_rules(target))
    return list(dict.fromkeys(result))


def extract_static_host_rules_by_view(
    targets: list[str] | tuple[str, ...],
    target_views: dict[str, str] | None = None,
) -> dict[str, list[str]]:
    """Group host-owned static bullets by view (shared, agy, codex), hoisting agy∩codex rules into shared."""
    from .sync_targets import infer_target_view

    grouped: dict[str, list[str]] = {"shared": [], "agy": [], "codex": []}
    for target in targets:
        view = infer_target_view(target, target_views)
        bullets = _extract_target_static_rules(target)
        if bullets:
            grouped.setdefault(view, []).extend(bullets)
    deduped = {view: list(dict.fromkeys(items)) for view, items in grouped.items()}
    agy_items = deduped.get("agy", [])
    codex_items = deduped.get("codex", [])
    if agy_items and codex_items:
        codex_by_lkey = {
            loose_bullet_key(item): item for item in codex_items if loose_bullet_key(item)
        }
        common_lkeys = {
            loose_bullet_key(item)
            for item in agy_items
            if loose_bullet_key(item) and loose_bullet_key(item) in codex_by_lkey
        }
        if common_lkeys:
            existing_shared_lkeys = {
                loose_bullet_key(item) for item in deduped["shared"] if loose_bullet_key(item)
            }
            for item in agy_items:
                lk = loose_bullet_key(item)
                if lk in common_lkeys and lk not in existing_shared_lkeys:
                    other = codex_by_lkey.get(lk)
                    deduped["shared"].append(prefer_clean_rule_variant(item, other) if other else item)
                    existing_shared_lkeys.add(lk)
    if deduped["shared"]:
        shared_lkeys = {
            loose_bullet_key(item) for item in deduped["shared"] if loose_bullet_key(item)
        }
        deduped["agy"] = [item for item in agy_items if loose_bullet_key(item) not in shared_lkeys]
        deduped["codex"] = [item for item in codex_items if loose_bullet_key(item) not in shared_lkeys]
    return deduped


_DATED_SNAPSHOT_RE = re.compile(
    r"(?:截至\s*20\d\d-\d\d-\d\d|20\d\d-\d\d-\d\d\s*(?:实测)?(?:记录|核查|核验)|"
    r"\bas of\s+20\d\d-\d\d-\d\d\b|\b20\d\d-\d\d-\d\d\s+(?:verified|observed|snapshot)\b)",
    re.IGNORECASE,
)
_CORE_PRIORITY_RE = re.compile(
    r"最高优先级|永久禁止|红线|\[PIN\]|严禁执行\s*`git push`|\b(?:CRITICAL|REDLINE|HARD RULE|NEVER|MUST NOT)\b",
    re.IGNORECASE,
)


def classify_l0_rule_priority(block: str, body: str = "") -> int:
    combined = f"{block}\n{body}".strip() if body else block
    dated = bool(_DATED_SNAPSHOT_RE.search(combined))
    if not dated and _CORE_PRIORITY_RE.search(combined):
        return 0
    if dated or re.search(
            r"/Users/[^`\s)）\"']+/(?:workspace|projects|repos|code|src)/[^`\s)）\"']+|"
            r"runbooks/[^`\s)）\"']+/SKILL\.md|~/\.codex/automations/", combined):
        return 2
    return 1


def revoked_bullet_keys(superseded: list[MemoryRecord] | None) -> set[str]:
    keys: set[str] = set()
    for record in superseded or []:
        candidates = [record.summary, record.title]
        try:
            data = json.loads(record.raw_memory)
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict):
            for field in ("extracted_tips", "extracted_preferences"):
                if isinstance(data.get(field), list):
                    candidates.extend(item for item in data[field] if isinstance(item, str))
            if isinstance(data.get("rollout_summary"), str):
                candidates.append(data["rollout_summary"])
        keys.update(bullet_key(item) for item in candidates if item and item.strip())
    return keys


def section_bounds(markdown: str, heading: str) -> tuple[int, int] | None:
    match = re.search(r"(?im)^##[ \t]+" + re.escape(heading) + r"[ \t]*\r?$", markdown)
    if not match:
        return None
    following = re.search(r"(?m)^#{1,2}[ \t]+", markdown[match.end():])
    return match.start(), match.end() + following.start() if following else len(markdown)


def _bullet_matches(text: str) -> list[re.Match]:
    matches = list(re.finditer(r"(?m)^(?P<indent>[ \t]{0,3})[-*+][ \t]+(?P<text>[^\r\n]+)", text))
    if not matches:
        return []
    # A nested list is part of its parent bullet, not a separate protected rule.
    minimum = min(len(match.group("indent").expandtabs(4)) for match in matches)
    return [match for match in matches if len(match.group("indent").expandtabs(4)) == minimum]


def section_bullets(markdown: str, heading: str) -> list[str]:
    bounds = section_bounds(markdown, heading)
    if not bounds:
        return []
    return [match.group("text").strip() for match in _bullet_matches(markdown[bounds[0]:bounds[1]])]


def split_rule_blocks(section: str) -> tuple[str, list[str]]:
    matches = _bullet_matches(section)
    if not matches:
        return section, []
    blocks = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(section)
        blocks.append((match.group("text") + section[match.end():end]).rstrip())
    return section[:matches[0].start()], blocks


def section_rule_blocks(markdown: str, heading: str) -> list[str]:
    bounds = section_bounds(markdown, heading)
    return split_rule_blocks(markdown[bounds[0]:bounds[1]])[1] if bounds else []


def resolve_revoked_bullets(markdown: str, records: list[MemoryRecord] | None = None,
                            explicit: list[str] | None = None) -> set[str]:
    blocks = [block for heading in ("General Tips", "User preferences")
              for block in section_rule_blocks(markdown, heading)]
    raw_candidates = list(explicit or [])
    keys = revoked_bullet_keys(records) | {bullet_key(item) for item in raw_candidates if item.strip()}
    loose_map: dict[str, str] = {}
    for record in records or []:
        for cand in (record.summary, record.title):
            if cand and cand.strip():
                loose_map.setdefault(bullet_key(cand), loose_bullet_key(cand))
        try:
            data = json.loads(record.raw_memory)
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict):
            for field in ("extracted_tips", "extracted_preferences"):
                if isinstance(data.get(field), list):
                    for item in data[field]:
                        if isinstance(item, str) and item.strip():
                            loose_map.setdefault(bullet_key(item), loose_bullet_key(item))
            if isinstance(data.get("rollout_summary"), str) and data["rollout_summary"].strip():
                loose_map.setdefault(bullet_key(data["rollout_summary"]), loose_bullet_key(data["rollout_summary"]))
    for item in raw_candidates:
        if item.strip():
            loose_map.setdefault(bullet_key(item), loose_bullet_key(item))

    resolved = set()
    for key in keys:
        exact = [block for block in blocks if bullet_key(block) == key]
        if exact:
            resolved.update(bullet_key(block) for block in exact)
            continue
        first_line = [block for block in blocks if bullet_key(block.split("\n", 1)[0]) == key]
        if len(first_line) == 1:
            resolved.add(bullet_key(first_line[0]))
            continue
        lkey = loose_map.get(key) or loose_bullet_key(key)
        if lkey:
            loose_exact = [block for block in blocks if loose_bullet_key(block) == lkey]
            if loose_exact:
                resolved.update(bullet_key(block) for block in loose_exact)
                continue
            loose_first = [block for block in blocks if loose_bullet_key(block.split("\n", 1)[0]) == lkey]
            if len(loose_first) == 1:
                resolved.add(bullet_key(loose_first[0]))
    return resolved


def remove_bullets(section: str, revoked_keys: set[str]) -> str:
    matches = _bullet_matches(section)
    if not matches:
        return section
    result = [section[:matches[0].start()]]
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(section)
        block = (match.group("text") + section[match.end():end]).rstrip()
        if bullet_key(block) not in revoked_keys:
            result.append(section[match.start():end])
    return "".join(result)


def dedupe_l0_escaped_variants(text: str) -> tuple[str, int]:
    """Deterministically deduplicate same-loose-key escaped rule variants across L0 rule sections."""
    removed_total = 0
    updated = text
    for heading in ("User Profile", "User preferences", "General Tips"):
        bounds = section_bounds(updated, heading)
        if not bounds:
            continue
        sec = updated[bounds[0]:bounds[1]]
        matches = _bullet_matches(sec)
        if len(matches) < 2:
            continue
        last_slice = sec[matches[-1].start():]
        last_content_end = matches[-1].start() + len(last_slice.rstrip("\r\n"))
        sec_tail = sec[last_content_end:]

        kept_entries: list[tuple[str, str, str]] = []  # (sep_before, marker_prefix, block_text)
        index_by_lkey: dict[str, int] = {}
        prev_content_end = matches[0].start()

        for idx, match in enumerate(matches):
            next_start = matches[idx + 1].start() if idx + 1 < len(matches) else last_content_end
            raw_item = sec[match.start():next_start].rstrip("\r\n")
            block = (match.group("text") + sec[match.end():next_start]).rstrip()
            marker_prefix = sec[match.start():match.start("text")] or "- "
            sep_before = sec[prev_content_end:match.start()] if idx > 0 else ""
            prev_content_end = match.start() + len(raw_item)

            lkey = loose_bullet_key(block)
            if not lkey:
                kept_entries.append((sep_before or "\n", marker_prefix, block))
                continue
            existing_pos = index_by_lkey.get(lkey)
            if existing_pos is None:
                index_by_lkey[lkey] = len(kept_entries)
                kept_entries.append((sep_before if idx == 0 else (sep_before or "\n"), marker_prefix, block))
            else:
                removed_total += 1
                old_sep, old_prefix, old_block = kept_entries[existing_pos]
                cleaner = prefer_clean_rule_variant(old_block, block)
                if cleaner != old_block:
                    kept_entries[existing_pos] = (old_sep, old_prefix, cleaner)

        rebuilt_sec = sec[:matches[0].start()] + "".join(
            sep + prefix + blk for sep, prefix, blk in kept_entries
        ) + sec_tail
        if rebuilt_sec != sec:
            updated = updated[:bounds[0]] + rebuilt_sec + updated[bounds[1]:]
    return updated, removed_total


_RULE_OVERLAP_STOP_WORDS = frozenset("the and for with use not only must default always never".split())


def rule_overlap_tokens(text: str) -> set[str]:
    clean = loose_bullet_key(text)
    tokens: set[str] = {
        tok
        for tok in re.findall(r"[a-z0-9_-]{2,}", clean)
        if any("a" <= ch <= "z" or "0" <= ch <= "9" for ch in tok) and tok not in _RULE_OVERLAP_STOP_WORDS
    }
    for sub in list(tokens):
        for part in re.split(r"[-_]+", sub):
            if len(part) >= 2 and part not in _RULE_OVERLAP_STOP_WORDS:
                tokens.add(part)
    for zh_run in re.findall(r"[\u4e00-\u9fff]{2,}", clean):
        for i in range(len(zh_run) - 1):
            tokens.add(zh_run[i : i + 2])
    return tokens


def rule_overlap_ratio(rule_a: str, rule_b: str) -> float:
    lka, lkb = loose_bullet_key(rule_a), loose_bullet_key(rule_b)
    if lka and lka == lkb:
        return 1.0
    ta = rule_overlap_tokens(rule_a)
    tb = rule_overlap_tokens(rule_b)
    if not ta or not tb:
        return 0.0
    return (2.0 * len(ta & tb)) / float(len(ta) + len(tb))


def has_near_duplicate_l0_rules(blocks: list[str], *, threshold: float = 0.65) -> bool:
    unique_by_exact: list[str] = []
    seen_exact: set[str] = set()
    for blk in blocks:
        ek = bullet_key(blk)
        if ek and ek not in seen_exact:
            seen_exact.add(ek)
            unique_by_exact.append(blk)
    for i in range(len(unique_by_exact)):
        for j in range(i + 1, len(unique_by_exact)):
            if rule_overlap_ratio(unique_by_exact[i], unique_by_exact[j]) >= threshold:
                return True
    return False


def find_near_duplicate_l0_rules(
    views: dict[str, str],
    *,
    threshold: float = 0.65,
) -> list[dict[str, object]]:
    """Detect near-duplicate bullet pairs within each L0 view & rule section."""
    shared_doc = views.get("shared", "") or ""
    shared_keys_by_sec = {
        heading: {bullet_key(blk) for blk in section_rule_blocks(shared_doc, heading) if bullet_key(blk)}
        for heading in ("General Tips", "User preferences")
    }
    results: list[dict[str, object]] = []
    seen_pairs: set[tuple[str, str, str]] = set()
    for view_name in ("shared", "agy", "codex"):
        doc = views.get(view_name, "") or ""
        if not doc.strip():
            continue
        for heading in ("General Tips", "User preferences"):
            blocks = section_rule_blocks(doc, heading)
            unique_blocks: list[str] = []
            seen_ek: set[str] = set()
            for blk in blocks:
                ek = bullet_key(blk)
                if ek and ek not in seen_ek:
                    seen_ek.add(ek)
                    unique_blocks.append(blk)
            sec_shared_keys = shared_keys_by_sec[heading]
            for i in range(len(unique_blocks)):
                for j in range(i + 1, len(unique_blocks)):
                    a_blk, b_blk = unique_blocks[i], unique_blocks[j]
                    ratio = rule_overlap_ratio(a_blk, b_blk)
                    if ratio < threshold:
                        continue
                    ka, kb = bullet_key(a_blk), bullet_key(b_blk)
                    pair_sig = (heading, min(ka, kb), max(ka, kb))
                    if pair_sig in seen_pairs:
                        continue
                    seen_pairs.add(pair_sig)
                    a_in_shared = ka in sec_shared_keys
                    b_in_shared = kb in sec_shared_keys
                    if a_in_shared and b_in_shared:
                        edit_view = "shared"
                    elif view_name == "agy" and (not a_in_shared or not b_in_shared):
                        edit_view = "agy_only" if (not a_in_shared and not b_in_shared) else "mixed_agy"
                    elif view_name == "codex" and (not a_in_shared or not b_in_shared):
                        edit_view = "codex_only" if (not a_in_shared and not b_in_shared) else "mixed_codex"
                    else:
                        edit_view = view_name
                    clean_choice = prefer_clean_rule_variant(a_blk, b_blk)
                    if clean_choice == a_blk and _escape_noise_count(a_blk) == _escape_noise_count(b_blk):
                        # When escape noise ties, prefer the one with clearer code/markdown formatting or shorter clean phrasing.
                        a_ticks = a_blk.count("`")
                        b_ticks = b_blk.count("`")
                        rec_side = "b" if b_ticks > a_ticks else "a"
                    else:
                        rec_side = "a" if clean_choice == a_blk else "b"
                    results.append({
                        "view": view_name,
                        "edit_view": edit_view,
                        "section": "tips" if heading == "General Tips" else "preferences",
                        "heading": heading,
                        "ratio": round(ratio, 4),
                        "rule_a": a_blk,
                        "rule_b": b_blk,
                        "a_in_shared": a_in_shared,
                        "b_in_shared": b_in_shared,
                        "recommended_keep": rec_side,
                    })
    results.sort(key=lambda item: float(item["ratio"]), reverse=True)
    return results

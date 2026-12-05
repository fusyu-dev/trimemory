from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any

from ..adapters.base import sanitize_secrets
from ..config import load_config, resolve_memory_home
from ..models import MemoryRecord, VALID_APPLICABILITIES, VALID_CATEGORIES
from ..storage import StateManager, StorageEngine


MAX_FILE_BYTES = 512 * 1024
MAX_UPLOAD_FILES = 100
MAX_UPLOAD_TOTAL_BYTES = 4 * 1024 * 1024
MAX_SCAN_FILES = 200

_MANAGED_BLOCK_PATTERNS = (
    re.compile(r"<!--\s*BEGIN TRIMEMORY\s*-->.*?<!--\s*END TRIMEMORY\s*-->", flags=re.DOTALL),
    re.compile(r"<!--\s*BEGIN AGENT-MEMORY\s*-->.*?<!--\s*END AGENT-MEMORY\s*-->", flags=re.DOTALL),
    re.compile(r"<trimemory\b[^>]*>.*?</trimemory>", flags=re.DOTALL),
    re.compile(r"<agent_memory\b[^>]*>.*?</agent_memory>", flags=re.DOTALL),
)

_SKIP_DIR_NAMES = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
    ".next",
    ".nuxt",
    ".cache",
    ".idea",
    ".DS_Store",
}

_ALLOWED_HIDDEN_RULE_DIRS = {
    ".cursor",
    ".claude",
    ".windsurf",
    ".roo",
    ".clinerules",
    ".github",
}

_ALLOWED_HIDDEN_RULE_FILES = {
    ".cursorrules",
    ".windsurfrules",
    ".clinerules",
    ".roorules",
}

_SENSITIVE_DIR_NAMES = {".ssh", ".aws", ".gnupg", ".kube", "keychain", "keychains"}
_SENSITIVE_FILE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx", ".keystore")
_SENSITIVE_FILE_NAMES = {"id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", ".netrc", ".npmrc", ".pypirc"}

_VALID_IMPORT_CATEGORIES = tuple(c for c in VALID_CATEGORIES if c != "task_group")
_TEXT_EXTS = {".md", ".markdown", ".mdc", ".txt"}


@dataclass(frozen=True)
class ImportSourceSpec:
    id: str
    kind: str  # "local" | "paste"
    name_en: str
    name_zh: str
    desc_en: str
    desc_zh: str
    default_paths: tuple[str, ...] = ()
    supports_custom_path: bool = False
    supports_paste: bool = False
    default_category: str = "note"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "name_en": self.name_en,
            "name_zh": self.name_zh,
            "desc_en": self.desc_en,
            "desc_zh": self.desc_zh,
            "default_paths": list(self.default_paths),
            "supports_custom_path": self.supports_custom_path,
            "supports_paste": self.supports_paste,
            "default_category": self.default_category,
        }


SOURCES: tuple[ImportSourceSpec, ...] = (
    ImportSourceSpec(
        id="claude_code",
        kind="local",
        name_en="Claude Code",
        name_zh="Claude Code",
        desc_en="Auto-scan ~/.claude/projects/*/memory/*.md, ~/.claude/CLAUDE.md, ~/.claude/rules/*.md, or a project folder.",
        desc_zh="自动扫描 ~/.claude/projects/*/memory/*.md、~/.claude/CLAUDE.md、~/.claude/rules/*.md 或指定项目目录。",
        default_paths=("~/.claude/projects/*/memory/*.md", "~/.claude/CLAUDE.md", "~/.claude/rules/*.md"),
        supports_custom_path=True,
        default_category="note",
    ),
    ImportSourceSpec(
        id="codex",
        kind="local",
        name_en="Codex Native Memories",
        name_zh="Codex 原生记忆",
        desc_en="Auto-scan ~/.codex/memories/ (summaries, MEMORY.md, rollouts, skills) and custom Codex rules.",
        desc_zh="自动扫描 ~/.codex/memories/（摘要、MEMORY.md、复盘与技能）及自定义规则文档。",
        default_paths=("~/.codex/memories/",),
        supports_custom_path=True,
        default_category="note",
    ),
    ImportSourceSpec(
        id="windsurf",
        kind="local",
        name_en="Windsurf",
        name_zh="Windsurf",
        desc_en="Auto-scan ~/.codeium/windsurf/memories/*.md, or project .windsurfrules / .windsurf/rules/.",
        desc_zh="自动扫描 ~/.codeium/windsurf/memories/*.md，或项目目录内的 .windsurfrules 与 .windsurf/rules/。",
        default_paths=("~/.codeium/windsurf/memories/*.md",),
        supports_custom_path=True,
        default_category="tip",
    ),
    ImportSourceSpec(
        id="cursor",
        kind="local",
        name_en="Cursor Rules",
        name_zh="Cursor 规则文档",
        desc_en="Scan ~/.cursor/rules/*.mdc or any repository's .cursor/rules/*.mdc and .cursorrules.",
        desc_zh="扫描 ~/.cursor/rules/*.mdc 或指定项目目录中的 .cursor/rules/*.mdc 与 .cursorrules。",
        default_paths=("~/.cursor/rules/*.mdc", "<project>/.cursor/rules/*.mdc", "<project>/.cursorrules"),
        supports_custom_path=True,
        default_category="tip",
    ),
    ImportSourceSpec(
        id="cline",
        kind="local",
        name_en="Cline / Roo Code",
        name_zh="Cline / Roo Code",
        desc_en="Scan ~/Documents/Cline/Rules, ~/.roo/rules, or project .clinerules / memory-bank/*.md.",
        desc_zh="扫描 ~/Documents/Cline/Rules、~/.roo/rules，或项目中的 .clinerules 与 memory-bank/*.md。",
        default_paths=("~/Documents/Cline/Rules/*.md", "~/.roo/rules/*.md", "<project>/memory-bank/*.md"),
        supports_custom_path=True,
        default_category="note",
    ),
    ImportSourceSpec(
        id="opencode",
        kind="local",
        name_en="OpenCode / Gemini CLI",
        name_zh="OpenCode / Gemini CLI",
        desc_en="Scan ~/.config/opencode/{AGENTS.md,memory/}, ~/.gemini/GEMINI.md, or project copilot-instructions.md.",
        desc_zh="扫描 ~/.config/opencode/{AGENTS.md,memory/}、~/.gemini/GEMINI.md 或项目 copilot-instructions.md。",
        default_paths=("~/.config/opencode/memory/*.md", "~/.config/opencode/AGENTS.md", "~/.gemini/GEMINI.md"),
        supports_custom_path=True,
        default_category="note",
    ),
    ImportSourceSpec(
        id="markdown",
        kind="local",
        name_en="Markdown / Folder",
        name_zh="通用 Markdown / 目录",
        desc_en="Scan any local .md / .mdc / .txt file or directory (including project agent rule files).",
        desc_zh="扫描任意本地 .md / .mdc / .txt 文件或文件夹（自动识别仓库内各 Agent 规则文件）。",
        default_paths=("<custom local path>",),
        supports_custom_path=True,
        default_category="note",
    ),
    ImportSourceSpec(
        id="chatgpt",
        kind="paste",
        name_en="ChatGPT (Saved Memories / Export)",
        name_zh="ChatGPT（已保存记忆 / 导出文本）",
        desc_en="Paste ChatGPT Saved Memories, Custom Instructions, or upload exported JSON / Markdown.",
        desc_zh="粘贴 ChatGPT 已保存记忆、自定义指令，或拖入导出的 JSON / Markdown 文件。",
        supports_paste=True,
        default_category="preference",
    ),
    ImportSourceSpec(
        id="claude_web",
        kind="paste",
        name_en="Claude Web / Desktop",
        name_zh="Claude 网页版 / 桌面端",
        desc_en="Paste Claude Memory summary, profile preferences, or upload exported Markdown / JSON.",
        desc_zh="粘贴 Claude 记忆摘要、个人偏好，或拖入导出的 Markdown / JSON 文件。",
        supports_paste=True,
        default_category="preference",
    ),
    ImportSourceSpec(
        id="gemini_app",
        kind="paste",
        name_en="Gemini App / Web (Saved Info)",
        name_zh="Gemini 桌面端 / 网页版（已保存信息）",
        desc_en="Paste Gemini Saved Info items or custom instructions to import into shared memory.",
        desc_zh="粘贴 Gemini 已保存信息（Saved Info）或自定义指令，一键导入共享记忆。",
        supports_paste=True,
        default_category="preference",
    ),
    ImportSourceSpec(
        id="generic_text",
        kind="paste",
        name_en="Exported Text / Markdown / JSON",
        name_zh="通用导出文本 / Markdown / JSON",
        desc_en="Paste notes, bullet lists, JSON exports, or drag-and-drop .md / .txt / .json files from any agent.",
        desc_zh="粘贴任意 Agent 导出的文本、清单、JSON，或拖拽多个 .md / .txt / .json 文件导入。",
        supports_paste=True,
        default_category="note",
    ),
)

_SOURCE_MAP: dict[str, ImportSourceSpec] = {s.id: s for s in SOURCES}
LOCAL_SOURCE_IDS: tuple[str, ...] = tuple(s.id for s in SOURCES if s.kind == "local")
PASTE_SOURCE_IDS: tuple[str, ...] = tuple(s.id for s in SOURCES if s.kind == "paste")


@dataclass
class ImportItem:
    record_id: str
    source_id: str
    source_key: str
    origin_label: str
    title: str
    body: str
    category: str = "note"
    workspace: str = ""
    applicability: str = "universal"
    tags: list[str] = field(default_factory=list)
    content_sha256: str = ""
    import_status: str = "new"  # "new" | "updated" | "unchanged" | "duplicate"
    existing_record_id: str = ""
    selected: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _norm_content_for_hash(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _content_fingerprint(title: str, body: str) -> str:
    payload = f"{_norm_content_for_hash(title)}\n{_norm_content_for_hash(body)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _body_fingerprint(body: str) -> str:
    return hashlib.sha256(_norm_content_for_hash(body).encode("utf-8")).hexdigest()


def _deterministic_import_id(source_id: str, source_key: str) -> str:
    digest = hashlib.sha256(f"{source_id}:{source_key}".encode("utf-8")).hexdigest()[:12]
    return f"import-{digest}"


def _slugify(text: str, fallback: str = "imported") -> str:
    raw = re.sub(r"[^\w-]+", "-", (text or "").strip().lower(), flags=re.UNICODE)
    raw = re.sub(r"-{2,}", "-", raw).strip("-_")
    if not raw:
        return fallback
    return raw[:72].strip("-_") or fallback


def _strip_managed_blocks(text: str) -> str:
    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    for pattern in _MANAGED_BLOCK_PATTERNS:
        cleaned = pattern.sub("", cleaned)
    return cleaned.strip()


def _is_sensitive_path(path: Path) -> bool:
    parts_lower = {p.lower() for p in path.parts}
    if parts_lower & _SENSITIVE_DIR_NAMES:
        return True
    name_lower = path.name.lower()
    if name_lower in _SENSITIVE_FILE_NAMES:
        return True
    if name_lower == ".env" or name_lower.startswith(".env."):
        return True
    if any(name_lower.endswith(sfx) for sfx in _SENSITIVE_FILE_SUFFIXES):
        return True
    if any(tok in name_lower for tok in ("credentials", "secret", "private_key", "id_rsa")) and name_lower.endswith(".json"):
        return True
    return False


def _safe_read_text(path: Path, *, root: Path | None = None, max_bytes: int = MAX_FILE_BYTES) -> tuple[str | None, str | None]:
    if _is_sensitive_path(path):
        return None, f"skipped sensitive file: {path.name}"
    try:
        resolved = path.resolve()
    except OSError as exc:
        return None, f"cannot resolve {path}: {exc}"
    if root is not None:
        try:
            root_resolved = root.resolve()
            resolved.relative_to(root_resolved)
        except (OSError, ValueError):
            return None, f"skipped symlink escaping root: {path.name}"
    try:
        st = resolved.stat()
    except OSError as exc:
        return None, f"cannot stat {path}: {exc}"
    if not resolved.is_file():
        return None, None
    if st.st_size == 0:
        return None, None
    if st.st_size > max_bytes:
        return None, f"skipped oversized file ({st.st_size} bytes > {max_bytes}): {path.name}"
    try:
        raw = resolved.read_bytes()
    except OSError as exc:
        return None, f"cannot read {path}: {exc}"
    if b"\x00" in raw:
        return None, f"skipped binary file: {path.name}"
    text = raw.decode("utf-8", errors="replace").lstrip("\ufeff")
    if not text.strip():
        return None, None
    return text, None


def _parse_yaml_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    m = re.match(r"^---\n(.*?)\n---(?:\n|\Z)", normalized, flags=re.DOTALL)
    if not m:
        return {}, normalized
    head = m.group(1)
    body = normalized[m.end():].lstrip("\n")
    meta: dict[str, Any] = {}
    lines = head.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if not line.strip() or line.lstrip().startswith("#"):
            idx += 1
            continue
        kv = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not kv:
            idx += 1
            continue
        key = kv.group(1).strip().lower()
        val = kv.group(2).strip()
        if val in (">", ">-", "|", "|-"):
            block_lines: list[str] = []
            idx += 1
            while idx < len(lines) and (lines[idx].startswith((" ", "\t")) or not lines[idx].strip()):
                block_lines.append(lines[idx].strip())
                idx += 1
            joiner = "\n" if val.startswith("|") else " "
            meta[key] = joiner.join(part for part in block_lines if part).strip()
            continue
        if not val:
            list_items: list[str] = []
            idx += 1
            while idx < len(lines) and re.match(r"^\s*-\s+(.+)$", lines[idx]):
                item_m = re.match(r"^\s*-\s+(.+)$", lines[idx])
                if item_m:
                    list_items.append(item_m.group(1).strip().strip("\"'"))
                idx += 1
            meta[key] = list_items if list_items else ""
            continue
        if val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            meta[key] = [x.strip().strip("\"'") for x in inner.split(",") if x.strip()] if inner else []
        elif val.lower() in ("true", "false"):
            meta[key] = val.lower() == "true"
        else:
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            meta[key] = val
        idx += 1
    return meta, body


def _extract_title_and_clean_body(body: str, meta: dict[str, Any], fallback_title: str) -> tuple[str, str]:
    clean = body.strip()
    meta_title = str(meta.get("name") or meta.get("title") or "").strip()
    h1_match = re.match(r"^#\s+(.+?)\s*(?:\n+|$)", clean)
    if h1_match:
        h1_title = h1_match.group(1).strip()
        rest = clean[h1_match.end():].strip()
        title = meta_title or h1_title or fallback_title
        return title[:160], (rest or clean)
    title = meta_title or str(meta.get("description") or "").strip()[:100] or fallback_title
    return title[:160], clean


def _decode_claude_project_dir(encoded: str) -> str:
    """Decode Claude Code's `-Users-alice-my-app` folder name via greedy filesystem matching."""
    raw = (encoded or "").strip()
    if not raw.startswith("-"):
        return ""
    tokens = [t for t in raw.lstrip("-").split("-") if t]
    if not tokens:
        return ""
    cur = Path("/")
    i = 0
    n = len(tokens)
    while i < n:
        matched_end = -1
        for end in range(n, i, -1):
            segment = "-".join(tokens[i:end])
            candidate = cur / segment
            try:
                if candidate.exists():
                    cur = candidate
                    matched_end = end
                    break
            except OSError:
                continue
        if matched_end < 0:
            # Also try dot-prefixed hidden directory segment (e.g. `.config`)
            for end in range(n, i, -1):
                segment = "." + "-".join(tokens[i:end])
                candidate = cur / segment
                try:
                    if candidate.exists():
                        cur = candidate
                        matched_end = end
                        break
                except OSError:
                    continue
        if matched_end < 0:
            return ""
        i = matched_end
    return str(cur) if str(cur) != "/" else ""


def _is_pure_markdown_index(body: str, sibling_names: set[str]) -> bool:
    """Return True when a MEMORY.md file only lists links to sibling markdown files."""
    if not sibling_names:
        return False
    link_re = re.compile(r"^\s*[-*+]\s+\[[^\]]+\]\(([^)]+)\)")
    non_empty = 0
    sibling_links = 0
    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        non_empty += 1
        lm = link_re.match(line)
        if lm:
            target_name = Path(lm.group(1).strip()).name
            if target_name in sibling_names:
                sibling_links += 1
    return non_empty > 0 and sibling_links == non_empty


def _normalize_category(value: str, fallback: str = "note") -> str:
    cand = (value or "").strip().lower()
    if cand in _VALID_IMPORT_CATEGORIES:
        return cand
    return fallback if fallback in _VALID_IMPORT_CATEGORIES else "note"


def _normalize_applicability(value: str, fallback: str = "universal") -> str:
    cand = (value or "").strip().lower()
    if cand in VALID_APPLICABILITIES:
        return cand
    return fallback if fallback in VALID_APPLICABILITIES else "universal"


def _merge_tags(source_id: str, *tag_groups: Any) -> list[str]:
    out: list[str] = ["imported", f"from:{source_id}"]
    seen = {t.lower() for t in out}
    for group in tag_groups:
        items = [group] if isinstance(group, str) else (list(group) if isinstance(group, (list, tuple, set)) else [])
        for raw in items:
            clean = str(raw or "").strip()
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                out.append(clean[:48])
    return out[:16]


def _make_item(
    *,
    source_id: str,
    source_key: str,
    origin_label: str,
    title: str,
    body: str,
    category: str,
    workspace: str = "",
    applicability: str = "universal",
    tags: list[str] | None = None,
) -> ImportItem | None:
    clean_body = sanitize_secrets((body or "").strip())
    if not clean_body:
        return None
    clean_title = sanitize_secrets((title or "").strip()) or "Imported Memory"
    clean_title = re.sub(r"\s+", " ", clean_title)[:160]
    cat = _normalize_category(category)
    app = _normalize_applicability(applicability)
    rec_id = _deterministic_import_id(source_id, source_key)
    fp = _content_fingerprint(clean_title, clean_body)
    return ImportItem(
        record_id=rec_id,
        source_id=source_id,
        source_key=source_key,
        origin_label=origin_label,
        title=clean_title,
        body=clean_body,
        category=cat,
        workspace=(workspace or "").strip(),
        applicability=app,
        tags=_merge_tags(source_id, tags or []),
        content_sha256=fp,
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


def _parse_markdown_file_item(
    file_path: Path,
    *,
    source_id: str,
    root: Path | None,
    default_category: str,
    workspace: str,
    applicability: str,
    extra_tags: list[str] | None = None,
    strip_managed: bool = True,
    source_key_prefix: str = "",
) -> tuple[ImportItem | None, str | None]:
    text, warn = _safe_read_text(file_path, root=root)
    if text is None:
        return None, warn
    meta, body = _parse_yaml_frontmatter(text)
    if strip_managed:
        body = _strip_managed_blocks(body)
    if not body.strip():
        return None, warn

    stem = file_path.stem
    if file_path.name.lower() == "skill.md":
        stem = file_path.parent.name
    fallback_title = stem.replace("-", " ").replace("_", " ").strip() or file_path.name
    title, clean_body = _extract_title_and_clean_body(body, meta, fallback_title)
    if not clean_body.strip():
        return None, warn

    # Map known frontmatter metadata cleanly
    cat = default_category
    fm_type = str(meta.get("type") or meta.get("category") or "").strip().lower()
    if fm_type in _VALID_IMPORT_CATEGORIES:
        cat = fm_type
    elif fm_type == "user":
        cat = "preference"
    elif fm_type == "feedback":
        cat = "tip"
    elif fm_type in ("project", "reference"):
        cat = "note"

    tags: list[str] = list(extra_tags or [])
    if fm_type == "reference":
        tags.append("reference")
    if isinstance(meta.get("tags"), list):
        tags.extend(str(t) for t in meta["tags"])
    if meta.get("alwaysapply") is True:
        tags.append("always-apply")
    globs_val = meta.get("globs")
    if isinstance(globs_val, str) and globs_val.strip():
        clean_body = f"Globs: `{globs_val.strip()}`\n\n" + clean_body
    desc_val = str(meta.get("description") or "").strip()
    if desc_val and desc_val.lower() not in clean_body[:240].lower() and desc_val != title:
        clean_body = f"> {desc_val}\n\n" + clean_body

    eff_ws = str(meta.get("workspace") or meta.get("cwd") or workspace or "").strip()
    eff_app = _normalize_applicability(str(meta.get("applicability") or applicability or "universal"))

    try:
        rel_key = str(file_path.resolve().relative_to(root.resolve())) if root else str(file_path.resolve())
    except (OSError, ValueError):
        rel_key = str(file_path.resolve())
    source_key = f"{source_key_prefix}{rel_key}" if source_key_prefix else rel_key
    origin_label = str(file_path)
    item = _make_item(
        source_id=source_id,
        source_key=source_key,
        origin_label=origin_label,
        title=title,
        body=clean_body,
        category=cat,
        workspace=eff_ws,
        applicability=eff_app,
        tags=tags,
    )
    return item, warn


def _split_markdown_by_headings(text: str, *, min_level: int = 1, max_level: int = 3) -> list[tuple[str, str]]:
    """Split markdown text on headings outside fenced code blocks."""
    lines = (text or "").replace("\r\n", "\n").splitlines()
    sections: list[tuple[str, list[str]]] = []
    cur_title = ""
    cur_lines: list[str] = []
    in_fence = False
    fence_char = ""
    heading_re = re.compile(rf"^(#{{{min_level},{max_level}}})\s+(.+?)\s*$")
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            ch = stripped[0]
            if not in_fence:
                in_fence = True
                fence_char = ch
            elif ch == fence_char:
                in_fence = False
                fence_char = ""
            cur_lines.append(line)
            continue
        if not in_fence:
            hm = heading_re.match(line)
            if hm:
                if cur_title or any(l.strip() for l in cur_lines):
                    sections.append((cur_title, cur_lines))
                cur_title = hm.group(2).strip()
                cur_lines = []
                continue
        cur_lines.append(line)
    if cur_title or any(l.strip() for l in cur_lines):
        sections.append((cur_title, cur_lines))
    out: list[tuple[str, str]] = []
    for title, body_lines in sections:
        body = "\n".join(body_lines).strip()
        if body:
            out.append((title, body))
    return out


def _split_bullet_items(text: str) -> list[str]:
    """Split top-level bullet or numbered items, preserving indented continuations."""
    lines = (text or "").replace("\r\n", "\n").splitlines()
    bullet_re = re.compile(r"^(?:[-*+•▪◦]|\d+[.)])\s+(.+)$")
    items: list[str] = []
    cur: list[str] = []
    for line in lines:
        m = bullet_re.match(line)
        if m:
            if cur:
                joined = "\n".join(cur).strip()
                if joined:
                    items.append(joined)
            cur = [m.group(1).strip()]
        elif cur and (line.startswith(("  ", "\t")) or not line.strip()):
            if line.strip():
                cur.append(line.rstrip())
        elif line.strip():
            if cur:
                joined = "\n".join(cur).strip()
                if joined:
                    items.append(joined)
                cur = []
            items.append(line.strip())
    if cur:
        joined = "\n".join(cur).strip()
        if joined:
            items.append(joined)
    return [x for x in items if x.strip()]


def _extract_json_memory_entries(raw: Any) -> list[dict[str, Any]]:
    """Extract normalized memory entries from ChatGPT / Claude / generic JSON exports."""
    rows: list[Any] = []
    if isinstance(raw, list):
        rows = raw
    elif isinstance(raw, dict):
        for key in ("memories", "items", "records", "facts", "saved_info", "notes", "entries", "data"):
            val = raw.get(key)
            if isinstance(val, list):
                rows = val
                break
        if not rows:
            # Handle single memory object or dict of key -> string/list
            if any(k in raw for k in ("content", "memory", "text", "body", "summary", "fact")):
                rows = [raw]
            else:
                for k, v in raw.items():
                    if isinstance(v, str) and v.strip():
                        rows.append({"title": str(k), "body": v.strip()})
                    elif isinstance(v, list):
                        for item in v:
                            if isinstance(item, str) and item.strip():
                                rows.append({"title": str(k), "body": item.strip()})
                            elif isinstance(item, dict):
                                rows.append(item)
    entries: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row, str) and row.strip():
            entries.append({"body": row.strip()})
        elif isinstance(row, dict):
            body = ""
            for bkey in ("body", "content", "memory", "summary", "text", "fact", "value", "description", "instruction"):
                val = row.get(bkey)
                if isinstance(val, str) and val.strip():
                    body = val.strip()
                    break
            if not body:
                continue
            title = str(row.get("title") or row.get("name") or "").strip()
            cat = str(row.get("category") or row.get("type") or "").strip()
            ws = str(row.get("workspace") or row.get("cwd") or "").strip()
            raw_tags = row.get("tags")
            tags = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []
            entries.append({"title": title, "body": body, "category": cat, "workspace": ws, "tags": tags})
    return entries


def _short_title_from_text(text: str, fallback: str = "Imported Memory") -> str:
    first_line = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
    first_line = re.sub(r"^(?:#{1,6}|[-*+•]|\d+[.)])\s+", "", first_line).strip()
    first_line = re.sub(r"\*\*([^*]+)\*\*", r"\1", first_line)
    if not first_line:
        return fallback
    if len(first_line) <= 72:
        return first_line
    # Trim cleanly at sentence/clause boundary if available
    for sep in ("。", ". ", "：", ": ", "；", "; "):
        pos = first_line.find(sep)
        if 8 <= pos <= 72:
            return first_line[:pos].strip()
    return first_line[:69].rstrip() + "…"


def parse_exported_text(
    text: str,
    *,
    source_id: str = "generic_text",
    origin_label: str = "pasted-text",
    split_mode: str = "auto",
    default_category: str = "",
    default_workspace: str = "",
    default_applicability: str = "universal",
    extra_tags: list[str] | None = None,
) -> tuple[list[ImportItem], list[str]]:
    """Parse pasted or exported text/Markdown/JSON into normalized ImportItems."""
    warnings: list[str] = []
    raw_text = (text or "").strip()
    if not raw_text:
        return [], warnings

    spec = _SOURCE_MAP.get(source_id)
    base_cat = _normalize_category(default_category or (spec.default_category if spec else "note"))
    app = _normalize_applicability(default_applicability)
    mode = (split_mode or "auto").strip().lower()
    if mode not in ("auto", "single", "headings", "bullets"):
        mode = "auto"

    items: list[ImportItem] = []

    # 1. Try JSON parsing first when text looks like JSON
    if raw_text[0] in ("{", "["):
        try:
            parsed_json = json.loads(raw_text)
        except ValueError:
            parsed_json = None
        if parsed_json is not None:
            entries = _extract_json_memory_entries(parsed_json)
            for idx, entry in enumerate(entries):
                body = entry["body"]
                title = entry.get("title") or _short_title_from_text(body, f"Imported #{idx + 1}")
                cat = _normalize_category(entry.get("category") or "", fallback=base_cat)
                ws = entry.get("workspace") or default_workspace
                key_hash = _body_fingerprint(f"{title}\n{body}")[:16]
                it = _make_item(
                    source_id=source_id,
                    source_key=f"json:{key_hash}",
                    origin_label=f"{origin_label} [#{idx + 1}]",
                    title=title,
                    body=body,
                    category=cat,
                    workspace=ws,
                    applicability=app,
                    tags=[*(extra_tags or []), *(entry.get("tags") or [])],
                )
                if it:
                    items.append(it)
            if items:
                return items, warnings

    # 2. Strip frontmatter & TriMemory managed blocks for text/markdown inputs
    meta, body = _parse_yaml_frontmatter(raw_text)
    body = _strip_managed_blocks(body)
    if not body:
        return [], warnings

    fm_ws = str(meta.get("workspace") or meta.get("cwd") or default_workspace or "").strip()
    fm_tags = list(extra_tags or [])
    if isinstance(meta.get("tags"), list):
        fm_tags.extend(str(t) for t in meta["tags"])
    fm_cat = _normalize_category(str(meta.get("category") or meta.get("type") or ""), fallback=base_cat)

    # Decide effective split strategy
    effective_mode = mode
    if mode == "auto":
        heading_secs = _split_markdown_by_headings(body, min_level=1, max_level=3)
        titled_secs = [s for s in heading_secs if s[0]]
        if len(titled_secs) >= 2:
            effective_mode = "headings"
        else:
            non_empty_lines = [ln for ln in body.splitlines() if ln.strip()]
            bullet_re = re.compile(r"^(?:[-*+•▪◦]|\d+[.)])\s+\S")
            bullet_lines = [ln for ln in non_empty_lines if bullet_re.match(ln)]
            has_heading = any(ln.lstrip().startswith("#") for ln in non_empty_lines)
            if not has_heading and len(non_empty_lines) >= 2 and (len(bullet_lines) / max(1, len(non_empty_lines))) >= 0.65:
                effective_mode = "bullets"
            elif source_id in ("chatgpt", "claude_web", "gemini_app") and not has_heading and len(non_empty_lines) >= 3 and all(len(ln) <= 320 for ln in non_empty_lines):
                # ChatGPT / Gemini Saved Info copy-paste often comes as one fact per line without bullets.
                effective_mode = "bullets"
            else:
                effective_mode = "single"

    if effective_mode == "headings":
        sections = _split_markdown_by_headings(body, min_level=1, max_level=3)
        for idx, (sec_title, sec_body) in enumerate(sections):
            title = sec_title or _short_title_from_text(sec_body, f"Section #{idx + 1}")
            key_hash = _body_fingerprint(f"{title}\n{sec_body}")[:16]
            it = _make_item(
                source_id=source_id,
                source_key=f"sec:{key_hash}",
                origin_label=f"{origin_label} · {title[:40]}",
                title=title,
                body=sec_body,
                category=fm_cat,
                workspace=fm_ws,
                applicability=app,
                tags=fm_tags,
            )
            if it:
                items.append(it)
    elif effective_mode == "bullets":
        bullets = _split_bullet_items(body)
        for idx, entry in enumerate(bullets):
            title = _short_title_from_text(entry, f"Memory #{idx + 1}")
            key_hash = _body_fingerprint(entry)[:16]
            it = _make_item(
                source_id=source_id,
                source_key=f"item:{key_hash}",
                origin_label=f"{origin_label} [#{idx + 1}]",
                title=title,
                body=entry,
                category=fm_cat,
                workspace=fm_ws,
                applicability=app,
                tags=fm_tags,
            )
            if it:
                items.append(it)
    else:
        fallback = Path(origin_label).stem if "." in origin_label and "/" not in origin_label else _short_title_from_text(body)
        title, clean_body = _extract_title_and_clean_body(body, meta, fallback)
        key_hash = _body_fingerprint(f"{title}\n{clean_body}")[:16]
        it = _make_item(
            source_id=source_id,
            source_key=f"doc:{key_hash}",
            origin_label=origin_label,
            title=title,
            body=clean_body,
            category=fm_cat,
            workspace=fm_ws,
            applicability=app,
            tags=fm_tags,
        )
        if it:
            items.append(it)

    return items, warnings


def parse_uploaded_files(
    files: list[dict[str, Any]],
    *,
    source_id: str = "generic_text",
    split_mode: str = "auto",
    default_category: str = "",
    default_workspace: str = "",
    default_applicability: str = "universal",
    extra_tags: list[str] | None = None,
) -> tuple[list[ImportItem], list[str]]:
    """Parse browser-uploaded text/markdown/json files (sent as JSON {name, content})."""
    if not isinstance(files, list):
        raise ValueError("files must be a list")
    if len(files) > MAX_UPLOAD_FILES:
        raise ValueError(f"too many uploaded files (max {MAX_UPLOAD_FILES})")
    items: list[ImportItem] = []
    warnings: list[str] = []
    total_bytes = 0
    for idx, entry in enumerate(files):
        if not isinstance(entry, dict):
            continue
        name = Path(str(entry.get("name") or f"upload-{idx + 1}.md")).name
        content = str(entry.get("content") or "")
        size = len(content.encode("utf-8"))
        if size == 0:
            continue
        if size > MAX_FILE_BYTES:
            warnings.append(f"skipped oversized upload ({size} bytes): {name}")
            continue
        total_bytes += size
        if total_bytes > MAX_UPLOAD_TOTAL_BYTES:
            warnings.append(f"stopped after reaching total upload limit ({MAX_UPLOAD_TOTAL_BYTES} bytes)")
            break
        if _is_sensitive_path(Path(name)):
            warnings.append(f"skipped sensitive filename: {name}")
            continue
        file_split = split_mode
        if split_mode == "auto" and Path(name).suffix.lower() in (".md", ".markdown", ".mdc"):
            # Individual Markdown/MDC files are already discrete documents unless the user explicitly asks to split them.
            file_split = "single"
        file_items, file_warns = parse_exported_text(
            content,
            source_id=source_id,
            origin_label=name,
            split_mode=file_split,
            default_category=default_category,
            default_workspace=default_workspace,
            default_applicability=default_applicability,
            extra_tags=extra_tags,
        )
        items.extend(file_items)
        warnings.extend(file_warns)
    return items, warnings


# --- Local Agent Scanners ---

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
            it, warn = _parse_markdown_file_item(
                base,
                source_id="claude_code",
                root=base.parent,
                default_category=default_category or "note",
                workspace=default_workspace or _infer_repo_workspace(base),
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(base))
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
                        it, warn = _parse_markdown_file_item(
                            fp,
                            source_id="claude_code",
                            root=base,
                            default_category=default_category or "note",
                            workspace=default_workspace or proj_ws,
                            applicability=default_applicability,
                            extra_tags=extra_tags,
                        )
                        if warn:
                            warnings.append(warn)
                        if it:
                            items.append(it)
                            detected_paths.append(str(fp))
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
            it, warn = _parse_markdown_file_item(
                fp,
                source_id="claude_code",
                root=base,
                default_category=cat,
                workspace=ws,
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(fp))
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
                it, warn = _parse_markdown_file_item(
                    fp,
                    source_id="claude_code",
                    root=claude_root,
                    default_category=default_category or "note",
                    workspace=default_workspace or proj_ws,
                    applicability=default_applicability,
                    extra_tags=extra_tags,
                )
                if warn:
                    warnings.append(warn)
                if it:
                    items.append(it)
                    detected_paths.append(str(fp))

    # 2. ~/.claude/CLAUDE.md and ~/.claude/rules/*.md
    global_claude = claude_root / "CLAUDE.md"
    if global_claude.is_file():
        it, warn = _parse_markdown_file_item(
            global_claude,
            source_id="claude_code",
            root=claude_root,
            default_category=default_category or "tip",
            workspace=default_workspace,
            applicability=default_applicability,
            extra_tags=[*extra_tags, "claude-global"],
        )
        if warn:
            warnings.append(warn)
        if it:
            items.append(it)
            detected_paths.append(str(global_claude))

    rules_dir = claude_root / "rules"
    if rules_dir.is_dir():
        for fp in sorted(rules_dir.rglob("*.md")):
            if not fp.is_file():
                continue
            it, warn = _parse_markdown_file_item(
                fp,
                source_id="claude_code",
                root=claude_root,
                default_category=default_category or "tip",
                workspace=default_workspace,
                applicability=default_applicability,
                extra_tags=[*extra_tags, "claude-rule"],
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(fp))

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
        it, warn = _parse_markdown_file_item(
            codex_mem_root,
            source_id="codex",
            root=codex_mem_root.parent,
            default_category=default_category or "note",
            workspace=default_workspace,
            applicability=default_applicability,
            extra_tags=extra_tags,
        )
        if warn:
            warnings.append(warn)
        if it:
            items.append(it)
            detected_paths.append(str(codex_mem_root))
        return items, warnings, detected_paths

    if codex_mem_root.is_dir():
        # 1. rollout_summaries/*.md
        roll_dir = codex_mem_root / "rollout_summaries"
        if roll_dir.is_dir():
            for fp in sorted(roll_dir.glob("*.md")):
                if not fp.is_file():
                    continue
                it, warn = _parse_markdown_file_item(
                    fp,
                    source_id="codex",
                    root=codex_mem_root,
                    default_category=default_category or "rollout",
                    workspace=default_workspace,
                    applicability=default_applicability,
                    extra_tags=extra_tags,
                )
                if warn:
                    warnings.append(warn)
                if it:
                    items.append(it)
                    detected_paths.append(str(fp))

        # 2. skills/*/SKILL.md
        skills_dir = codex_mem_root / "skills"
        if skills_dir.is_dir():
            for fp in sorted(skills_dir.glob("*/SKILL.md")):
                if not fp.is_file():
                    continue
                it, warn = _parse_markdown_file_item(
                    fp,
                    source_id="codex",
                    root=codex_mem_root,
                    default_category=default_category or "runbook",
                    workspace=default_workspace,
                    applicability=default_applicability,
                    extra_tags=extra_tags,
                )
                if warn:
                    warnings.append(warn)
                if it:
                    items.append(it)
                    detected_paths.append(str(fp))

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
            it, warn = _parse_markdown_file_item(
                codex_agents,
                source_id="codex",
                root=user_home / ".codex",
                default_category=default_category or "tip",
                workspace=default_workspace,
                applicability=default_applicability,
                extra_tags=[*extra_tags, "codex-agents"],
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(codex_agents))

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
            it, warn = _parse_markdown_file_item(
                base,
                source_id="windsurf",
                root=base.parent,
                default_category=default_category or "tip",
                workspace=default_workspace or _infer_repo_workspace(base),
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(base))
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
            it, warn = _parse_markdown_file_item(
                fp,
                source_id="windsurf",
                root=base,
                default_category=default_category or "tip",
                workspace=ws,
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(fp))
        return items, warnings, detected_paths

    ws_mem_dir = user_home / ".codeium" / "windsurf" / "memories"
    if ws_mem_dir.is_dir():
        for fp in sorted(ws_mem_dir.rglob("*")):
            if not fp.is_file() or fp.suffix.lower() not in _TEXT_EXTS:
                continue
            cat = default_category or ("tip" if "rule" in fp.stem.lower() else "note")
            it, warn = _parse_markdown_file_item(
                fp,
                source_id="windsurf",
                root=ws_mem_dir,
                default_category=cat,
                workspace=default_workspace,
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(fp))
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
            it, warn = _parse_markdown_file_item(
                base,
                source_id="cursor",
                root=base.parent,
                default_category=default_category or "tip",
                workspace=default_workspace or _infer_repo_workspace(base),
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(base))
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
            it, warn = _parse_markdown_file_item(
                fp,
                source_id="cursor",
                root=base,
                default_category=default_category or "tip",
                workspace=ws,
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(fp))
        return items, warnings, detected_paths

    user_rules = user_home / ".cursor" / "rules"
    if user_rules.is_dir():
        for fp in sorted(user_rules.rglob("*")):
            if not fp.is_file() or fp.suffix.lower() not in _TEXT_EXTS:
                continue
            it, warn = _parse_markdown_file_item(
                fp,
                source_id="cursor",
                root=user_rules,
                default_category=default_category or "tip",
                workspace=default_workspace,
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(fp))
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
            it, warn = _parse_markdown_file_item(
                base,
                source_id="cline",
                root=base.parent,
                default_category=default_category or "note",
                workspace=default_workspace or _infer_repo_workspace(base),
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(base))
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
            it, warn = _parse_markdown_file_item(
                fp,
                source_id="cline",
                root=base,
                default_category=cat,
                workspace=ws,
                applicability=default_applicability,
                extra_tags=[*extra_tags, *extra],
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(fp))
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
            it, warn = _parse_markdown_file_item(
                fp,
                source_id="cline",
                root=root_dir,
                default_category=default_category or "tip",
                workspace=default_workspace,
                applicability=default_applicability,
                extra_tags=[*extra_tags, tag],
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(fp))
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
            it, warn = _parse_markdown_file_item(
                base,
                source_id="opencode",
                root=base.parent,
                default_category=default_category or "note",
                workspace=default_workspace or _infer_repo_workspace(base),
                applicability=default_applicability,
                extra_tags=extra_tags,
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(base))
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
            it, warn = _parse_markdown_file_item(
                fp,
                source_id="opencode",
                root=base,
                default_category=cat,
                workspace=ws,
                applicability=default_applicability,
                extra_tags=[*extra_tags, *extra],
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(fp))
        return items, warnings, detected_paths

    # Auto-detect OpenCode global config + Gemini CLI ~/.gemini/GEMINI.md
    oc_dir = user_home / ".config" / "opencode"
    if oc_dir.is_dir():
        oc_agents = oc_dir / "AGENTS.md"
        if oc_agents.is_file() and oc_agents.resolve() not in sync_targets:
            it, warn = _parse_markdown_file_item(
                oc_agents,
                source_id="opencode",
                root=oc_dir,
                default_category=default_category or "tip",
                workspace=default_workspace,
                applicability=default_applicability,
                extra_tags=[*extra_tags, "opencode"],
            )
            if warn:
                warnings.append(warn)
            if it:
                items.append(it)
                detected_paths.append(str(oc_agents))
        oc_mem = oc_dir / "memory"
        if oc_mem.is_dir():
            for fp in sorted(oc_mem.rglob("*.md")):
                if not fp.is_file():
                    continue
                it, warn = _parse_markdown_file_item(
                    fp,
                    source_id="opencode",
                    root=oc_dir,
                    default_category=default_category or "note",
                    workspace=default_workspace,
                    applicability=default_applicability,
                    extra_tags=[*extra_tags, "opencode"],
                )
                if warn:
                    warnings.append(warn)
                if it:
                    items.append(it)
                    detected_paths.append(str(fp))

    gemini_md = user_home / ".gemini" / "GEMINI.md"
    if gemini_md.is_file() and gemini_md.resolve() not in sync_targets:
        it, warn = _parse_markdown_file_item(
            gemini_md,
            source_id="opencode",
            root=user_home / ".gemini",
            default_category=default_category or "tip",
            workspace=default_workspace,
            applicability=default_applicability,
            extra_tags=[*extra_tags, "gemini-cli"],
        )
        if warn:
            warnings.append(warn)
        if it:
            items.append(it)
            detected_paths.append(str(gemini_md))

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

        it, warn = _parse_markdown_file_item(
            base,
            source_id="markdown",
            root=base.parent,
            default_category=default_category or "note",
            workspace=default_workspace or _infer_repo_workspace(base),
            applicability=default_applicability,
            extra_tags=extra_tags,
        )
        if warn:
            warnings.append(warn)
        if it:
            items.append(it)
            detected_paths.append(str(base))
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
        it, warn = _parse_markdown_file_item(
            fp,
            source_id="markdown",
            root=base,
            default_category=cat,
            workspace=ws,
            applicability=default_applicability,
            extra_tags=extra_tags,
        )
        if warn:
            warnings.append(warn)
        if it:
            items.append(it)
            detected_paths.append(str(fp))

    return items, warnings, detected_paths


def _sync_target_paths(home: Path) -> set[Path]:
    try:
        cfg = load_config(home)
        return {Path(p).expanduser().resolve() for p in (cfg.instruction_targets or []) if str(p).strip()}
    except Exception:
        return set()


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
    tags = list(extra_tags or [])
    if source_id == "claude_code":
        return _scan_claude_code(
            user_home=user_home,
            custom_path=custom_path,
            default_category=default_category,
            default_workspace=default_workspace,
            default_applicability=default_applicability,
            extra_tags=tags,
        )
    if source_id == "codex":
        return _scan_codex(
            user_home=user_home,
            custom_path=custom_path,
            sync_targets=sync_targets,
            default_category=default_category,
            default_workspace=default_workspace,
            default_applicability=default_applicability,
            extra_tags=tags,
        )
    if source_id == "windsurf":
        return _scan_windsurf(
            user_home=user_home,
            custom_path=custom_path,
            default_category=default_category,
            default_workspace=default_workspace,
            default_applicability=default_applicability,
            extra_tags=tags,
        )
    if source_id == "cursor":
        return _scan_cursor(
            user_home=user_home,
            custom_path=custom_path,
            default_category=default_category,
            default_workspace=default_workspace,
            default_applicability=default_applicability,
            extra_tags=tags,
        )
    if source_id == "cline":
        return _scan_cline(
            user_home=user_home,
            custom_path=custom_path,
            default_category=default_category,
            default_workspace=default_workspace,
            default_applicability=default_applicability,
            extra_tags=tags,
        )
    if source_id == "opencode":
        return _scan_opencode(
            user_home=user_home,
            custom_path=custom_path,
            sync_targets=sync_targets,
            default_category=default_category,
            default_workspace=default_workspace,
            default_applicability=default_applicability,
            extra_tags=tags,
        )
    if source_id == "markdown":
        return _scan_markdown_folder(
            custom_path=custom_path,
            memory_home=home,
            default_category=default_category,
            default_workspace=default_workspace,
            default_applicability=default_applicability,
            extra_tags=tags,
        )
    raise ValueError(f"unsupported local import source: {source_id}")


def _annotate_existing_status(items: list[ImportItem], home: Path) -> list[ImportItem]:
    """Compare candidate items read-only against existing active records for idempotency."""
    existing_by_id: dict[str, MemoryRecord] = {}
    existing_body_hashes: dict[str, str] = {}

    db_file = home / "storage" / "memory.sqlite"
    if db_file.is_file():
        engine = StorageEngine(memory_home=home, read_only=True)
        offset = 0
        while True:
            page = engine.list_records(status="active", limit=250, offset=offset)
            for rec in page:
                existing_by_id[rec.id] = rec
                if rec.category != "task_group":
                    bh = _body_fingerprint(rec.summary)
                    existing_body_hashes.setdefault(bh, rec.id)
            if len(page) < 250:
                break
            offset += len(page)

    seen_batch_ids: set[str] = set()
    seen_batch_bodies: set[str] = set()
    deduped: list[ImportItem] = []

    for item in items:
        if item.record_id in seen_batch_ids:
            continue
        seen_batch_ids.add(item.record_id)
        body_fp = _body_fingerprint(item.body)

        ex = existing_by_id.get(item.record_id)
        if ex is not None:
            ex_fp = _content_fingerprint(ex.title, ex.summary)
            item.existing_record_id = ex.id
            if ex_fp == item.content_sha256:
                item.import_status = "unchanged"
                item.selected = False
            else:
                item.import_status = "updated"
                item.selected = True
        elif body_fp in existing_body_hashes:
            item.import_status = "duplicate"
            item.existing_record_id = existing_body_hashes[body_fp]
            item.selected = False
        elif body_fp in seen_batch_bodies:
            item.import_status = "duplicate"
            item.selected = False
        else:
            item.import_status = "new"
            item.selected = True
        seen_batch_bodies.add(body_fp)
        deduped.append(item)

    return deduped


def detect_sources(
    *,
    memory_home: str | Path | None = None,
    user_home: str | Path | None = None,
    project_path: str | Path | None = None,
) -> dict[str, Any]:
    """Read-only probe of all supported local and export-based memory sources."""
    home = resolve_memory_home(memory_home)
    u_home = Path(user_home).expanduser().resolve() if user_home else Path.home().resolve()
    sync_targets = _sync_target_paths(home)
    proj = Path(project_path).expanduser().resolve() if project_path and str(project_path).strip() else None

    results: list[dict[str, Any]] = []
    total_detected_items = 0
    for spec in SOURCES:
        entry = spec.to_dict()
        if spec.kind == "local":
            if spec.id == "markdown" and proj is None:
                entry.update(detected=False, item_count=0, file_count=0, detected_paths=[])
            else:
                items, _warns, paths = _scan_local_source(
                    spec.id,
                    home=home,
                    user_home=u_home,
                    custom_path=proj if spec.id == "markdown" else None,
                    sync_targets=sync_targets,
                )
                uniq_paths = list(dict.fromkeys(paths))
                entry.update(
                    detected=len(items) > 0,
                    item_count=len(items),
                    file_count=len(uniq_paths),
                    detected_paths=uniq_paths[:8],
                )
                total_detected_items += len(items)
        else:
            entry.update(detected=False, item_count=0, file_count=0, detected_paths=[])
        results.append(entry)

    return {
        "sources": results,
        "local_detected_count": sum(1 for r in results if r["kind"] == "local" and r["detected"]),
        "total_detected_items": total_detected_items,
    }


def preview_import(
    *,
    source: str,
    path: str | Path | None = None,
    text: str = "",
    files: list[dict[str, Any]] | None = None,
    split_mode: str = "auto",
    default_category: str = "",
    default_workspace: str = "",
    default_applicability: str = "universal",
    extra_tags: list[str] | None = None,
    memory_home: str | Path | None = None,
    user_home: str | Path | None = None,
) -> dict[str, Any]:
    """Read-only preview of importable items with secret redaction and dedupe status."""
    home = resolve_memory_home(memory_home)
    u_home = Path(user_home).expanduser().resolve() if user_home else Path.home().resolve()
    src = (source or "").strip().lower()
    if not src:
        raise ValueError("source is required")
    if src != "auto" and src not in _SOURCE_MAP:
        raise ValueError(f"unsupported import source: {source}")

    clean_path = Path(str(path).strip()) if path and str(path).strip() else None
    clean_tags = [str(t).strip() for t in (extra_tags or []) if str(t).strip()]
    sync_targets = _sync_target_paths(home)

    raw_items: list[ImportItem] = []
    warnings: list[str] = []

    if src == "auto":
        for local_id in LOCAL_SOURCE_IDS:
            if local_id == "markdown" and clean_path is None:
                continue
            s_items, s_warns, _ = _scan_local_source(
                local_id,
                home=home,
                user_home=u_home,
                custom_path=clean_path if local_id == "markdown" else None,
                sync_targets=sync_targets,
                default_category=default_category,
                default_workspace=default_workspace,
                default_applicability=default_applicability,
                extra_tags=clean_tags,
            )
            raw_items.extend(s_items)
            warnings.extend(s_warns)
    elif _SOURCE_MAP[src].kind == "local":
        if src == "markdown" and clean_path is None and not (text or "").strip() and not files:
            raise ValueError("path is required for markdown folder/file import")
        if clean_path is not None or src != "markdown":
            s_items, s_warns, _ = _scan_local_source(
                src,
                home=home,
                user_home=u_home,
                custom_path=clean_path,
                sync_targets=sync_targets,
                default_category=default_category,
                default_workspace=default_workspace,
                default_applicability=default_applicability,
                extra_tags=clean_tags,
            )
            raw_items.extend(s_items)
            warnings.extend(s_warns)
        if files:
            f_items, f_warns = parse_uploaded_files(
                files,
                source_id=src,
                split_mode=split_mode,
                default_category=default_category,
                default_workspace=default_workspace,
                default_applicability=default_applicability,
                extra_tags=clean_tags,
            )
            raw_items.extend(f_items)
            warnings.extend(f_warns)
        if (text or "").strip():
            t_items, t_warns = parse_exported_text(
                text,
                source_id=src,
                origin_label="pasted-markdown",
                split_mode=split_mode,
                default_category=default_category,
                default_workspace=default_workspace,
                default_applicability=default_applicability,
                extra_tags=clean_tags,
            )
            raw_items.extend(t_items)
            warnings.extend(t_warns)
    else:
        # Paste / exported text / uploaded files source
        if clean_path is not None:
            resolved_p = clean_path.expanduser().resolve()
            if resolved_p.is_file():
                file_txt, warn = _safe_read_text(resolved_p, root=resolved_p.parent)
                if warn:
                    warnings.append(warn)
                if file_txt:
                    p_items, p_warns = parse_exported_text(
                        file_txt,
                        source_id=src,
                        origin_label=str(resolved_p),
                        split_mode=split_mode,
                        default_category=default_category,
                        default_workspace=default_workspace,
                        default_applicability=default_applicability,
                        extra_tags=clean_tags,
                    )
                    raw_items.extend(p_items)
                    warnings.extend(p_warns)
            else:
                warnings.append(f"file not found: {resolved_p}")
        if files:
            f_items, f_warns = parse_uploaded_files(
                files,
                source_id=src,
                split_mode=split_mode,
                default_category=default_category,
                default_workspace=default_workspace,
                default_applicability=default_applicability,
                extra_tags=clean_tags,
            )
            raw_items.extend(f_items)
            warnings.extend(f_warns)
        if (text or "").strip():
            t_items, t_warns = parse_exported_text(
                text,
                source_id=src,
                origin_label=f"{src}-paste",
                split_mode=split_mode,
                default_category=default_category,
                default_workspace=default_workspace,
                default_applicability=default_applicability,
                extra_tags=clean_tags,
            )
            raw_items.extend(t_items)
            warnings.extend(t_warns)

    annotated = _annotate_existing_status(raw_items, home)
    counts = {
        "total": len(annotated),
        "new": sum(1 for x in annotated if x.import_status == "new"),
        "updated": sum(1 for x in annotated if x.import_status == "updated"),
        "unchanged": sum(1 for x in annotated if x.import_status == "unchanged"),
        "duplicate": sum(1 for x in annotated if x.import_status == "duplicate"),
        "selected_default": sum(1 for x in annotated if x.selected),
    }
    return {
        "source": src,
        "items": [x.to_dict() for x in annotated],
        "counts": counts,
        "warnings": list(dict.fromkeys(warnings)),
    }


def execute_import(
    items: list[dict[str, Any] | ImportItem],
    *,
    memory_home: str | Path | None = None,
    create_backup: bool = True,
    force_unchanged: bool = False,
    run_consolidate: bool = False,
    config: Any = None,
) -> dict[str, Any]:
    """Atomically write selected ImportItems into L2 storage (with optional pre-backup & consolidation)."""
    if not isinstance(items, list):
        raise ValueError("items must be a list")

    home = resolve_memory_home(memory_home)
    engine = StorageEngine(memory_home=home)
    state = StateManager(memory_home=home)
    engine.ensure_seed_files()

    prepared: list[dict[str, Any]] = []
    skipped = 0

    for raw in items:
        row = raw.to_dict() if isinstance(raw, ImportItem) else (dict(raw) if isinstance(raw, dict) else None)
        if row is None:
            continue
        if row.get("selected") is False:
            skipped += 1
            continue
        title = sanitize_secrets(str(row.get("title") or "").strip())
        body = sanitize_secrets(str(row.get("body") or row.get("summary") or "").strip())
        if not title or not body:
            skipped += 1
            continue
        source_id = str(row.get("source_id") or row.get("source_agent") or "generic_text").strip().lower()
        if not re.fullmatch(r"[a-z0-9_-]{1,32}", source_id):
            source_id = "generic_text"
        category = str(row.get("category") or "note").strip().lower()
        if category not in _VALID_IMPORT_CATEGORIES:
            raise ValueError(f"invalid import category: {category}")
        applicability = str(row.get("applicability") or "universal").strip().lower()
        if applicability not in VALID_APPLICABILITIES:
            raise ValueError(f"invalid applicability: {applicability}")
        workspace = str(row.get("workspace") or "").strip()
        raw_tags = row.get("tags")
        tags = _merge_tags(source_id, raw_tags if isinstance(raw_tags, list) else [])

        source_key = str(row.get("source_key") or "").strip()
        rec_id = str(row.get("record_id") or "").strip()
        if not rec_id or not re.fullmatch(r"import-[0-9a-f]{12}", rec_id):
            eff_key = source_key or _body_fingerprint(f"{title}\n{body}")[:16]
            rec_id = _deterministic_import_id(source_id, eff_key)
        fp = _content_fingerprint(title, body)
        prepared.append({
            "record_id": rec_id,
            "source_id": source_id,
            "title": title[:160],
            "body": body,
            "category": category,
            "workspace": workspace,
            "applicability": applicability,
            "tags": tags,
            "content_sha256": fp,
        })

    if not prepared:
        return {
            "status": "noop",
            "imported": 0,
            "updated": 0,
            "skipped": skipped,
            "backup": None,
            "records": [],
        }

    # Check if anything will actually change before creating a backup snapshot.
    will_write = force_unchanged
    if not will_write:
        for entry in prepared:
            ex_probe = engine.get_record(entry["record_id"])
            if ex_probe is None or ex_probe.is_active != 1 or _content_fingerprint(ex_probe.title, ex_probe.summary) != entry["content_sha256"]:
                will_write = True
                break
    if not will_write:
        return {
            "status": "noop",
            "imported": 0,
            "updated": 0,
            "skipped": skipped + len(prepared),
            "backup": None,
            "records": [],
        }

    # IMPORTANT: `create_backup` acquires all locks (`consolidate -> state -> storage -> consolidation`),
    # so it MUST run BEFORE entering `with state.lock("consolidate")` to avoid lock re-entry deadlock.
    backup_info: dict[str, Any] | None = None
    if create_backup:
        backup_info = engine.create_backup(label="pre-import")

    imported_count = 0
    updated_count = 0
    saved_records: list[dict[str, Any]] = []

    with state.lock("consolidate", timeout=15.0):
        for entry in prepared:
            existing = engine.get_record(entry["record_id"])
            if (
                existing is not None
                and existing.is_active == 1
                and existing.clean_status == "active"
                and not force_unchanged
                and _content_fingerprint(existing.title, existing.summary) == entry["content_sha256"]
            ):
                skipped += 1
                continue
            slug = _slugify(entry["title"], fallback=entry["record_id"])
            # Keep transcript_path="" so Stage-2 `_check_dirty_privacy` does not attempt live session-adapter lookup.
            rec = MemoryRecord(
                id=entry["record_id"],
                source_agent=entry["source_id"],
                slug=slug,
                category=entry["category"],
                title=entry["title"],
                workspace=entry["workspace"],
                tags=entry["tags"],
                summary=entry["body"],
                raw_memory=entry["body"],
                applicability=entry["applicability"],
                transcript_path="",
            )
            saved = engine.upsert_record(rec, mark_consolidated=False)
            if existing is not None:
                updated_count += 1
            else:
                imported_count += 1
            saved_records.append(saved.to_dict())

    consolidation_result: dict[str, Any] | None = None
    if run_consolidate and (imported_count + updated_count) > 0:
        from ..pipelines.async_pipeline import run_consolidate as _run_consolidate
        consolidation_result = _run_consolidate(memory_home=home, if_dirty=True, config=config)

    return {
        "status": "ok" if (imported_count + updated_count) > 0 else "noop",
        "imported": imported_count,
        "updated": updated_count,
        "skipped": skipped,
        "backup": (backup_info.get("destination") or backup_info.get("backup_dir")) if isinstance(backup_info, dict) else None,
        "records": saved_records,
        **({"consolidation": consolidation_result} if consolidation_result is not None else {}),
    }

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
from pathlib import Path
import re
from typing import Any

from ..models import VALID_APPLICABILITIES, VALID_CATEGORIES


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


SOURCE_SPECS: tuple[ImportSourceSpec, ...] = (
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

SOURCES: tuple[ImportSourceSpec, ...] = SOURCE_SPECS
SOURCE_SPECS_BY_ID: dict[str, ImportSourceSpec] = {s.id: s for s in SOURCE_SPECS}
_SOURCE_MAP: dict[str, ImportSourceSpec] = SOURCE_SPECS_BY_ID
LOCAL_SOURCE_IDS: tuple[str, ...] = tuple(s.id for s in SOURCE_SPECS if s.kind == "local")
PASTE_SOURCE_IDS: tuple[str, ...] = tuple(s.id for s in SOURCE_SPECS if s.kind == "paste")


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

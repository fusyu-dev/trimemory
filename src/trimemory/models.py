from __future__ import annotations

__doc__ = """Shared data models, exceptions, and protocol contracts for TriMemory.

Compatible with macOS /usr/bin/python3 (Python 3.9.6+) and Python 3.10+.
"""

from dataclasses import asdict, dataclass, field
from typing import Any

VERSION = "2.1.0"

VALID_CATEGORIES = (
    "preference",
    "tip",
    "rollout",
    "troubleshooting",
    "note",
    "runbook",
    "task_group",
)
VALID_APPLICABILITIES = ("universal", "agy_only", "codex_only", "unknown")

MANAGED_BLOCK_BEGIN = "<!-- BEGIN TRIMEMORY -->"
MANAGED_BLOCK_END = "<!-- END TRIMEMORY -->"


class TriMemoryError(RuntimeError):
    """Base error for TriMemory operations."""


class ProviderError(TriMemoryError):
    """Raised when an LLMProvider fails to return valid structured output."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        retry_after_sec: float | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = bool(retryable)
        self.retry_after_sec = retry_after_sec


class SafetyGateError(TriMemoryError):
    """Raised when Stage-2 consolidation violates rule-conservation safety gates."""


class ConservationError(TriMemoryError):
    """Raised when migration fails mathematical conservation assertions."""


@dataclass
class CanonicalTurn:
    user_text: str
    assistant_text: str
    timestamp: float = 0.0


@dataclass
class CanonicalSession:
    session_key: str
    source_agent: str
    raw_session_id: str
    workspace: str
    source_path: str
    source_mtime: float
    turns: list[CanonicalTurn] = field(default_factory=list)
    has_nomem: bool = False
    skip_reason: str | None = None
    recalled_files: list[str] = field(default_factory=list)


@dataclass
class MemoryRecord:
    id: str
    source_agent: str
    slug: str
    category: str
    title: str
    workspace: str = ""
    tags: list[str] = field(default_factory=list)
    summary: str = ""
    raw_memory: str = ""
    source_file: str | None = None
    created_at: int = 0
    updated_at: int = 0
    consolidated_at: int | None = None
    recall_count: int = 0
    last_recalled_at: int | None = None
    valid_from: int = 0
    valid_to: int | None = None
    is_active: int = 1
    clean_status: str = "active"
    matched_snippet: str = ""
    score: float = 0.0
    applicability: str = "universal"
    source_sha256: str = ""
    transcript_path: str = ""
    match_line: int | None = None
    match_heading: str | None = None
    body_chars: int | None = None
    body_lines: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Stage1ExtractionResult:
    should_retain: bool
    category: str = "rollout"
    title: str = ""
    slug: str = ""
    tags: list[str] = field(default_factory=list)
    workspace: str = ""
    rollout_summary: str = ""
    extracted_tips: list[str] = field(default_factory=list)
    extracted_preferences: list[str] = field(default_factory=list)
    superseded_slugs: list[str] = field(default_factory=list)
    revoked_rules: list[str] = field(default_factory=list)
    applicability: str = "universal"
    scope: str = "global"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StrategyLLMRequest:
    system_prompt: str
    user_prompt: str
    json_schema: dict[str, Any]
    schema_name: str


@dataclass
class ConsolidationPatch:
    updated_l0_summary: str
    updated_l1_handbook: str
    tips_list: list[str] = field(default_factory=list)
    preferences_list: list[str] = field(default_factory=list)
    changelog: str = ""
    processed_ids: list[str] = field(default_factory=list)
    updated_l0_agy: str = ""
    updated_l0_codex: str = ""
    rescoping_revoked: list[str] = field(default_factory=list)
    revoked_l1_groups: list[str] = field(default_factory=list)

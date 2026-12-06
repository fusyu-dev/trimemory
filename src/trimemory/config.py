from __future__ import annotations

__doc__ = """Configuration management and path resolution for TriMemory.

Respects TRIMEMORY_HOME environment variable for strict sandbox isolation in tests.
Never uses macOS Keychain; stores optional API credentials in 0600 local config or env vars.
"""

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

VALID_LANGUAGES = ("auto", "en", "zh")
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_STAGE1_MODEL = "gpt-6-luna"
DEFAULT_STAGE2_MODEL = "gpt-6.2-sol"


def normalize_language(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val in ("en", "en-us", "en-gb", "english"):
        return "en"
    if val in ("zh", "zh-cn", "zh-hans", "chinese"):
        return "zh"
    return "auto"


def resolve_memory_home(override: str | Path | None = None) -> Path:
    if override is not None and str(override).strip():
        return Path(override).expanduser().resolve()
    env_home = os.environ.get("TRIMEMORY_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".trimemory").resolve()


@dataclass
class ProviderConfig:
    type: str = "openai-responses"
    model: str = DEFAULT_STAGE1_MODEL
    base_url: str = DEFAULT_OPENAI_BASE_URL
    api_key: str = ""
    api_key_env: str = "OPENAI_API_KEY"
    cli_bin: str = ""
    reasoning_effort: str = ""
    strict_schema: bool = True
    timeout_sec: int = 300
    extra_headers: dict[str, str] = field(default_factory=dict)

    def resolve_api_key(self) -> str:
        if self.api_key:
            return self.api_key
        if self.api_key_env:
            return os.environ.get(self.api_key_env, "")
        return os.environ.get("OPENAI_API_KEY", "")

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None, default_model: str, default_effort: str = "") -> ProviderConfig:
        raw = dict(data or {})
        provider_type = str(raw.get("type") or os.environ.get("TRIMEMORY_PROVIDER_TYPE") or "openai-responses")
        if "reasoning_effort" in raw:
            raw_effort = raw["reasoning_effort"]
            effort = "" if raw_effort is None else str(raw_effort)
        else:
            effort = default_effort
        if "base_url" in raw:
            base_url = str(raw.get("base_url") or "")
        elif provider_type in ("openai-responses", "openai-chat"):
            base_url = DEFAULT_OPENAI_BASE_URL
        else:
            base_url = ""
        if "api_key_env" in raw:
            api_key_env = str(raw.get("api_key_env") or "")
        elif provider_type in ("openai-responses", "openai-chat"):
            api_key_env = "OPENAI_API_KEY"
        else:
            api_key_env = ""
        default_timeout = 1800 if provider_type == "agy-cli" else 300
        return cls(
            type=provider_type,
            model=str(raw.get("model") or default_model),
            base_url=base_url,
            api_key=str(raw.get("api_key") or ""),
            api_key_env=api_key_env,
            cli_bin=str(raw.get("cli_bin") or ""),
            reasoning_effort=effort,
            strict_schema=bool(raw.get("strict_schema", True)),
            timeout_sec=int(raw.get("timeout_sec") or default_timeout),
            extra_headers=dict(raw.get("extra_headers") or {}),
        )


@dataclass
class IngestConfig:
    idle_seconds: int = 7200
    max_scan_per_run: int = 4
    enabled_adapters: list[str] = field(default_factory=lambda: ["agy", "codex"])
    agy_brain_dir: str = ""
    codex_home_dir: str = ""
    exclude_all_codex_exec: bool = False
    codex_delegated_markers: list[str] = field(default_factory=lambda: [
        "Code Review Subagent",
        "Architecture Review Subagent",
        "Engineering Subagent",
        "代码审查 Subagent",
        "架构审查 Subagent",
        "工程 Subagent",
    ])

    def resolve_agy_brain_dir(self) -> Path:
        env_val = os.environ.get("TRIMEMORY_AGY_BRAIN_DIR", "").strip()
        if env_val:
            return Path(env_val).expanduser().resolve()
        if self.agy_brain_dir:
            return Path(self.agy_brain_dir).expanduser().resolve()
        return (Path.home() / ".gemini" / "antigravity" / "brain").resolve()

    def resolve_codex_home_dir(self) -> Path:
        env_val = os.environ.get("TRIMEMORY_CODEX_HOME", "").strip()
        if env_val:
            return Path(env_val).expanduser().resolve()
        if self.codex_home_dir:
            return Path(self.codex_home_dir).expanduser().resolve()
        return (Path.home() / ".codex").resolve()

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> IngestConfig:
        raw = dict(data or {})
        enabled = raw.get("enabled_adapters")
        markers = raw.get("codex_delegated_markers")
        return cls(
            idle_seconds=int(raw.get("idle_seconds", 7200)),
            max_scan_per_run=int(raw.get("max_scan_per_run", 4)),
            enabled_adapters=list(enabled) if isinstance(enabled, list) else ["agy", "codex"],
            agy_brain_dir=str(raw.get("agy_brain_dir") or ""),
            codex_home_dir=str(raw.get("codex_home_dir") or ""),
            exclude_all_codex_exec=bool(raw.get("exclude_all_codex_exec", False)),
            codex_delegated_markers=([item for item in markers if isinstance(item, str) and item]
                                      if isinstance(markers, list) else cls().codex_delegated_markers),
        )


@dataclass
class ScheduleConfig:
    scan_interval_minutes: int = 30
    consolidate_hour: int = 4
    consolidate_minute: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ScheduleConfig:
        raw = dict(data or {})
        return cls(
            scan_interval_minutes=max(1, min(1440, int(raw.get("scan_interval_minutes", 30)))),
            consolidate_hour=max(0, min(23, int(raw.get("consolidate_hour", 4)))),
            consolidate_minute=max(0, min(59, int(raw.get("consolidate_minute", 0)))),
        )


def default_instruction_targets() -> list[str]:
    home = Path.home()
    return [
        str(home / ".gemini" / "config" / "AGENTS.md"),
        str(home / ".codex" / "AGENTS.md"),
    ]


@dataclass
class AppConfig:
    version: int = 1
    strategy: str = "three_tier"
    language: str = field(default_factory=lambda: normalize_language(os.environ.get("TRIMEMORY_LANGUAGE", "auto")))
    stage1_provider: ProviderConfig = field(
        default_factory=lambda: ProviderConfig(
            type=os.environ.get("TRIMEMORY_PROVIDER_TYPE") or "openai-responses",
            model=os.environ.get("TRIMEMORY_EXTRACT_MODEL", DEFAULT_STAGE1_MODEL),
            base_url=DEFAULT_OPENAI_BASE_URL,
            api_key_env="OPENAI_API_KEY",
            reasoning_effort="",
            timeout_sec=300,
        )
    )
    stage2_provider: ProviderConfig = field(
        default_factory=lambda: ProviderConfig(
            type=os.environ.get("TRIMEMORY_PROVIDER_TYPE") or "openai-responses",
            model=os.environ.get("TRIMEMORY_CONSOLIDATE_MODEL", DEFAULT_STAGE2_MODEL),
            base_url=DEFAULT_OPENAI_BASE_URL,
            api_key_env="OPENAI_API_KEY",
            reasoning_effort="",
            timeout_sec=300,
        )
    )
    provider_presets: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {
            "openai_responses": {
                "type": "openai-responses",
                "base_url": DEFAULT_OPENAI_BASE_URL,
                "api_key_env": "OPENAI_API_KEY",
                "model": DEFAULT_STAGE2_MODEL,
                "reasoning_effort": "",
                "timeout_sec": 300,
            },
            "openai_chat": {
                "type": "openai-chat",
                "base_url": DEFAULT_OPENAI_BASE_URL,
                "api_key_env": "OPENAI_API_KEY",
                "model": DEFAULT_STAGE1_MODEL,
                "strict_schema": True,
                "timeout_sec": 300,
            },
            "codex_cli": {
                "type": "codex-cli",
                "model": "gpt-6.2-sol",
                "timeout_sec": 600,
            },
            "claude_cli": {
                "type": "claude-cli",
                "model": "claude-sonnet-5-5",
                "timeout_sec": 600,
            },
            "agy_cli": {
                "type": "agy-cli",
                "model": "gemini-4-neon-medium",
                "reasoning_effort": "medium",
                "timeout_sec": 1800,
            },
        }
    )
    ingest: IngestConfig = field(default_factory=IngestConfig)
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    instruction_targets: list[str] = field(default_factory=default_instruction_targets)
    target_views: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> AppConfig:
        raw = dict(data or {})
        s1_default = os.environ.get("TRIMEMORY_EXTRACT_MODEL", DEFAULT_STAGE1_MODEL)
        s2_default = os.environ.get("TRIMEMORY_CONSOLIDATE_MODEL", DEFAULT_STAGE2_MODEL)
        s1_raw = dict(raw.get("stage1_provider") or {})
        s2_raw = dict(raw.get("stage2_provider") or {})
        s1_type = str(s1_raw.get("type") or os.environ.get("TRIMEMORY_PROVIDER_TYPE") or "openai-responses")
        s2_type = str(s2_raw.get("type") or os.environ.get("TRIMEMORY_PROVIDER_TYPE") or "openai-responses")
        if "timeout_sec" not in s2_raw:
            s2_raw["timeout_sec"] = 300
        targets = raw.get("instruction_targets")
        lang_raw = raw.get("language") if "language" in raw else os.environ.get("TRIMEMORY_LANGUAGE", "auto")
        return cls(
            version=int(raw.get("version", 1)),
            strategy=str(raw.get("strategy") or "three_tier"),
            language=normalize_language(lang_raw),
            stage1_provider=ProviderConfig.from_dict(
                s1_raw,
                s1_default,
                default_effort="medium" if s1_type == "agy-cli" else "",
            ),
            stage2_provider=ProviderConfig.from_dict(
                s2_raw,
                s2_default,
                default_effort="medium" if s2_type == "agy-cli" else "",
            ),
            provider_presets=dict(raw.get("provider_presets") or cls().provider_presets),
            ingest=IngestConfig.from_dict(raw.get("ingest")),
            schedule=ScheduleConfig.from_dict(raw.get("schedule")),
            instruction_targets=(
                [str(p) for p in targets]
                if isinstance(targets, list)
                else default_instruction_targets()
            ),
            target_views=dict(raw.get("target_views") or {}),
        )


def load_config(memory_home: str | Path | None = None) -> AppConfig:
    home = resolve_memory_home(memory_home)
    cfg_path = home / "config.json"
    if not cfg_path.is_file():
        return AppConfig()
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    return AppConfig.from_dict(data)


def save_config(cfg: AppConfig, memory_home: str | Path | None = None) -> Path:
    home = resolve_memory_home(memory_home)
    home.mkdir(parents=True, exist_ok=True)
    cfg_path = home / "config.json"
    fd, tmp_name = tempfile.mkstemp(prefix=".config.json.", suffix=".tmp", dir=str(home))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(cfg.to_dict(), handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, cfg_path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return cfg_path

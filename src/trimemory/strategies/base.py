from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from trimemory.models import CanonicalSession, ConsolidationPatch, MemoryRecord, Stage1ExtractionResult, StrategyLLMRequest
from trimemory.providers import LLMProvider


class MemoryStrategy(ABC):
    name: str

    @abstractmethod
    def build_stage1_request(self, session: CanonicalSession) -> StrategyLLMRequest:
        raise NotImplementedError

    @abstractmethod
    def build_active_remember_request(self, instruction: str, *, workspace: str = "", source_agent: str = "manual", existing_l0_summary: str = "", active_candidates: list[dict[str, str]] | None = None) -> StrategyLLMRequest:
        raise NotImplementedError

    @abstractmethod
    def parse_stage1_result(self, raw_json: dict[str, Any], *, default_workspace: str = "") -> Stage1ExtractionResult:
        raise NotImplementedError

    @abstractmethod
    def run_consolidation(self, *, provider: LLMProvider, dirty_records: list[MemoryRecord], current_l0_summary: str, current_l1_handbook: str, mode: str = "batch_daily", superseded_records: list[MemoryRecord] | None = None, revoked_rules: list[str] | None = None, allow_shrink: bool = False) -> ConsolidationPatch:
        raise NotImplementedError


_STRATEGIES: dict[str, type[MemoryStrategy]] = {}


def register_strategy(strategy: type[MemoryStrategy]) -> type[MemoryStrategy]:
    _STRATEGIES[strategy.name] = strategy
    return strategy


def get_strategy(name: str) -> MemoryStrategy:
    try:
        return _STRATEGIES[name]()
    except KeyError as exc:
        raise ValueError("Unknown memory strategy: " + name) from exc

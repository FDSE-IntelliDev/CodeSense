"""Protocol-normalized, query-local accounting of provider-reported tokens."""

from __future__ import annotations

import math
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

TOKEN_USAGE_SCHEMA = "token-usage:1"
DEFAULT_CACHE_WRITE_WEIGHT = 1.25
DEFAULT_CACHE_READ_WEIGHT = 0.10
ATOM_FIELDS = (
    "uncached_input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
)


def _mapping(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _count(value: object) -> int | None:
    """Treat absent/invalid measurements as unknown rather than measured zero."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


@dataclass(frozen=True, slots=True)
class TokenUsageRecord:
    """Four exclusive buckets; derived totals never double-count cached input."""

    protocol: str
    llm_calls: int | None
    usage_available: bool
    uncached_input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    cache_read_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    stages: tuple[dict, ...] = ()

    @property
    def unique_input_tokens(self) -> int | None:
        return (
            self.uncached_input_tokens + self.cache_creation_input_tokens
            if self.usage_available
            else None
        )

    @property
    def total_input_tokens(self) -> int | None:
        return (
            self.unique_input_tokens + self.cache_read_input_tokens
            if self.usage_available
            else None
        )

    @property
    def total_tokens(self) -> int | None:
        return self.total_input_tokens + self.output_tokens if self.usage_available else None

    def to_dict(self) -> dict[str, object]:
        """Serialize counts only; no display weights, request text or credentials."""
        return {
            "schema_version": TOKEN_USAGE_SCHEMA,
            "protocol": self.protocol,
            "llm_calls": self.llm_calls,
            "usage_available": self.usage_available,
            **{key: getattr(self, key) for key in ATOM_FIELDS},
            "unique_input_tokens": self.unique_input_tokens,
            "total_input_tokens": self.total_input_tokens,
            "total_tokens": self.total_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "stages": [dict(stage) for stage in self.stages],
        }


def normalize_openai_usage(raw: object, *, calls: int | None = 1) -> TokenUsageRecord:
    """OpenAI prompt/input counts already include cache reads and writes."""
    value = _mapping(raw)
    prompt = _count(value.get("prompt_tokens", value.get("input_tokens")))
    output = _count(value.get("completion_tokens", value.get("output_tokens")))
    detail = _mapping(value.get("prompt_tokens_details", value.get("input_tokens_details")))
    cached = _count(detail.get("cached_tokens", 0))
    creation = _count(detail.get("cache_creation_input_tokens", 0))
    reasoning = _count(_mapping(value.get("completion_tokens_details")).get("reasoning_tokens"))
    if None in (prompt, output, cached, creation):
        return TokenUsageRecord("openai_chat", _count(calls), False)
    # Inconsistent provider details cannot create negative/overlapping buckets.
    cached = min(cached, prompt)
    creation = min(creation, prompt - cached)
    return TokenUsageRecord(
        "openai_chat",
        _count(calls),
        True,
        prompt - cached - creation,
        creation,
        cached,
        output,
        reasoning,
    )


def normalize_anthropic_usage(raw: object, *, calls: int | None = None) -> TokenUsageRecord:
    """Anthropic input excludes both cache buckets; all four are exclusive."""
    value = _mapping(raw)
    counts = [
        _count(value.get(key, 0) if key.startswith("cache_") else value.get(key))
        for key in (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
            "output_tokens",
        )
    ]
    if None in counts:
        return TokenUsageRecord("anthropic_messages", _count(calls), False)
    reasoning = _count(value.get("thinking_tokens")) or None
    return TokenUsageRecord("anthropic_messages", _count(calls), True, *counts, reasoning)


def zero_token_usage() -> TokenUsageRecord:
    """Explicitly mark a route known to have issued no model requests."""
    return TokenUsageRecord("none", 0, True, 0, 0, 0, 0)


def extract_token_usage(runtime: object) -> TokenUsageRecord | None:
    """Prefer normalized reports; derive legacy provider usage without mutation."""
    value = _mapping(runtime)
    normalized = _mapping(value.get("token_usage"))
    if normalized.get("schema_version") == TOKEN_USAGE_SCHEMA:
        atoms = [_count(normalized.get(key)) for key in ATOM_FIELDS]
        available = normalized.get("usage_available") is True and None not in atoms
        stages = normalized.get("stages")
        return TokenUsageRecord(
            str(normalized.get("protocol") or "unknown"),
            _count(normalized.get("llm_calls")),
            available,
            *(atoms if available else (None,) * 4),
            _count(normalized.get("reasoning_tokens")) if available else None,
            tuple(dict(stage) for stage in stages if isinstance(stage, Mapping))
            if isinstance(stages, list)
            else (),
        )
    raw = value.get("usage")
    calls = _count(value.get("num_turns"))
    if not isinstance(raw, Mapping):
        # Historical Claude timeouts can report turns without a usage envelope.
        # Keep that known measurement without fabricating token buckets.
        return normalize_anthropic_usage(None, calls=calls) if calls is not None else None
    if any(
        key in raw
        for key in (
            "prompt_tokens",
            "completion_tokens",
            "prompt_tokens_details",
            "input_tokens_details",
        )
    ):
        return normalize_openai_usage(raw, calls=calls)
    return normalize_anthropic_usage(raw, calls=calls)


def effective_token_count(
    token_usage: TokenUsageRecord | Mapping,
    *,
    cache_write_weight: float = DEFAULT_CACHE_WRITE_WEIGHT,
    cache_read_weight: float = DEFAULT_CACHE_READ_WEIGHT,
) -> float | None:
    """Display-only weighted processing count; it is not a currency estimate."""
    for weight in (cache_write_weight, cache_read_weight):
        if (
            isinstance(weight, bool)
            or not isinstance(weight, (int, float))
            or not math.isfinite(weight)
            or weight < 0
        ):
            raise ValueError("cache weights must be finite non-negative numbers")
    raw = token_usage.to_dict() if isinstance(token_usage, TokenUsageRecord) else token_usage
    if raw.get("usage_available") is not True:
        return None
    atoms = [raw.get(key) for key in ATOM_FIELDS]
    # Display summaries may contain fractional means; accept finite numbers,
    # but never coerce booleans/strings or turn invalid measurements into costs.
    if any(
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
        for value in atoms
    ):
        return None
    uncached, creation, cached, output = atoms
    return uncached + cache_write_weight * creation + cache_read_weight * cached + output


@dataclass
class _Tally:
    calls: int = 0
    available: bool = True
    atoms: list[int] = field(default_factory=lambda: [0, 0, 0, 0])
    reasoning: int | None = None

    def add(self, record: TokenUsageRecord) -> None:
        self.calls += record.llm_calls or 0
        self.available &= record.usage_available
        if record.usage_available:
            for i, name in enumerate(ATOM_FIELDS):
                self.atoms[i] += getattr(record, name)
        if record.reasoning_tokens is not None:
            self.reasoning = (self.reasoning or 0) + record.reasoning_tokens

    def record(self, *, stages: tuple[dict, ...] = ()) -> TokenUsageRecord:
        available = self.available and self.calls > 0
        return TokenUsageRecord(
            "openai_chat",
            self.calls,
            available,
            *(self.atoms if available else (None,) * 4),
            self.reasoning if available else None,
            stages,
        )


class UsageTracker:
    """Single-query accounting; recording one response takes constant work."""

    def __init__(self) -> None:
        self._total = _Tally()
        self._stages: dict[str, _Tally] = {}

    @property
    def calls(self) -> int:
        return self._total.calls

    def record_openai(self, stage: str, raw_usage: object, *, model: str = "") -> None:
        record = normalize_openai_usage(raw_usage)
        self._total.add(record)
        if stage not in self._stages:
            self._stages[stage] = _Tally()
        self._stages[stage].add(record)

    def snapshot(self) -> TokenUsageRecord:
        stages = []
        for name, tally in self._stages.items():
            row = tally.record().to_dict()
            row.update(stage=name, calls=row.pop("llm_calls"))
            row.pop("stages")
            stages.append(row)
        return self._total.record(stages=tuple(stages))


_ACTIVE: ContextVar[UsageTracker | None] = ContextVar("codesense_usage", default=None)


@contextmanager
def track_usage():
    """Reset even on exceptions; nested and concurrent searches stay isolated."""
    tracker = UsageTracker()
    token = _ACTIVE.set(tracker)
    try:
        yield tracker
    finally:
        _ACTIVE.reset(token)


def record_active_openai_usage(
    stage: str, raw_usage: object, *, model: str = "", tracker: UsageTracker | None = None
) -> None:
    """Explicit injection overrides ambient tracking, without double-counting."""
    target = tracker if tracker is not None else _ACTIVE.get()
    if target is not None:
        target.record_openai(stage, raw_usage, model=model)

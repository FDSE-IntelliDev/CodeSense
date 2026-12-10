"""Evaluation context: every external dependency an operator needs.

Everything is injected through the constructor. Nothing here reads config,
opens a database, or touches global state, which keeps operators testable
against in-memory implementations and lets storage change without touching
them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from codesense.ql.fields import DEFAULT_FIELD_WEIGHTS, FieldWeights
from codesense.ql.frag import ParseDiagnostic
from codesense.ql.judge import Judge, NullJudge
from codesense.ql.store.base import EdgeStore, ExpansionTable, PostingIndex, SymbolStore

__all__ = ["EvalContext"]


@dataclass(frozen=True, slots=True)
class EvalContext:
    """Bundles index access and scoring parameters for the operators."""

    symbols: SymbolStore
    postings: PostingIndex
    expansion: ExpansionTable
    edges: EdgeStore
    declaration_count: int | None = None
    field_weights: FieldWeights = field(default=DEFAULT_FIELD_WEIGHTS)

    #: Intent judge. Defaults to a null implementation that decides nothing,
    #: rather than `None`, so `intent`'s degradation path is genuinely
    #: exercised in environments without an LLM -- a bug there surfaces in
    #: tests instead of in production.
    judge: Judge = field(default_factory=NullJudge)

    #: Floor on normalised ICF. Below it a term contributes nothing --
    #: `get`, on 207 of 1718 symbols, is "similar" to everything and
    #: expanding it only adds noise. 0.34 corresponds to a raw ICF of about
    #: 2.5 on the sample project, where log(1718) is about 7.45.
    icf_floor: float = 0.34

    #: Minimum score for a single piece of evidence. Anything below is
    #: dropped so the evidence trail does not drown in noise.
    min_hit_score: float = 1e-6
    parse_diagnostics: tuple[ParseDiagnostic, ...] = ()
    languages: tuple[str, ...] = ()

    # Query-time compatibility for existing indexes; independently ablatable.
    normalize_identifier_affixes: bool = True
    normalized_identifier_weight: float = 0.9
    subtoken_fallback: bool = True
    subtoken_weight: float = 0.5
    subtoken_cap: float = 0.65

    cohere_boost: float = 0.20
    dedup_cross_unit_terms: bool = True
    low_priority_kind_weight: float = 0.5
    # Same landed token is one fact within each lexical-style satisfier.
    dedup_within_unit_terms: bool = True
    # Reverse dependency evidence is weaker, especially through shared helpers.
    project_backward_decay: float = 0.85
    project_hub_fanout_pivot: float = 5.0

    def __post_init__(self) -> None:
        """Reject invalid query-time ranking controls before any retrieval work."""
        for name in ("cohere_boost", "low_priority_kind_weight"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
                or (name == "low_priority_kind_weight" and value > 1)
            ):
                raise ValueError(f"invalid {name}: expected a finite non-negative weight")
        for name in ("dedup_cross_unit_terms", "dedup_within_unit_terms"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a bool")
        for name in ("project_backward_decay", "project_hub_fanout_pivot"):
            value = getattr(self, name)
            decay = name == "project_backward_decay"
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or (not 0 < value <= 1 if decay else value < 0)
            ):
                expected = "a finite weight in (0, 1]" if decay else "a finite non-negative number"
                raise ValueError(f"invalid {name}: expected {expected}")

    @property
    def population(self) -> int:
        """Declaration population used by scoring and selectivity statistics.

        Contexts constructed by callers predating file Elements omit the
        injected count, so they retain their original all-elements behavior.
        """
        return self.symbols.count() if self.declaration_count is None else self.declaration_count

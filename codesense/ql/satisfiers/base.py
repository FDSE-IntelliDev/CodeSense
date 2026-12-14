"""Satisfiers: the ways a query unit can be satisfied.

Deciding whether code is "about performance" is only weakly served by
lexical matching. Annotations, structural position, modifiers and semantic
similarity can satisfy the same unit, so units are decoupled from lexical
matching and `Satisfier` is where that decoupling lands.

Design: ``docs/design/04-query-unit.md``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import ClassVar

from codesense.ql.context import EvalContext
from codesense.ql.fields import IndexField
from codesense.ql.frag import UnitHit
from codesense.ql.registry import Registry
from codesense.ql.store.base import Expansion, TermInfo
from codesense.ql.term_resolution import TermResolver
from codesense.ql.unit import Term

__all__ = ["SATISFIERS", "Satisfier", "collect_term_hits"]

HitsBySymbol = Mapping[int, tuple[UnitHit, ...]]

#: Marks a surface form that the caller supplied rather than one expanded to.
_EXACT = "exact"

#: Satisfier types by name, so compiled output can construct them.
SATISFIERS: Registry[type[Satisfier]] = Registry("satisfier")


@dataclass(frozen=True, slots=True)
class _TermHit:
    """Local provenance for trimming compounds without parsing display text."""

    hit: UnitHit
    is_subtoken: bool = False
    token_details: Mapping[str, str] | None = None


def _deduplicate_field_hits(entries: Sequence[_TermHit], *, min_hit_score: float) -> list[UnitHit]:
    """Keep the strongest contribution per token in two linear passes.

    Choosing by whole-hit score would let a weak compound child displace a
    stronger exact term. Preserve intact hits, including their capped score;
    only compounds that lose a token need rebuilding.
    """
    if len(entries) <= 1:
        return [entry.hit for entry in entries]
    winners: dict[tuple[str, str], tuple[float, bool, str, int]] = {}
    for idx, entry in enumerate(entries):
        for token, weight in entry.hit.term_weights:
            priority = (-weight, entry.is_subtoken, entry.hit.detail, idx)
            key = entry.hit.field, token
            if key not in winners or priority < winners[key]:
                winners[key] = priority
    kept = []
    for idx, entry in enumerate(entries):
        hit = entry.hit
        remaining = tuple((t, w) for t, w in hit.term_weights if winners[(hit.field, t)][-1] == idx)
        if not remaining:
            continue
        if len(remaining) == len(hit.term_weights):
            kept.append(hit)
        elif (score := sum(w for _, w in remaining)) >= min_hit_score:
            # Only compound hits can be partially retained; their per-token
            # details were captured before merging, never inferred from text.
            assert entry.token_details is not None
            kept.append(
                replace(
                    hit,
                    score=score,
                    term_weights=remaining,
                    detail="; ".join(entry.token_details[t] for t, _ in remaining),
                )
            )
    return kept


class Satisfier(ABC):
    """Evaluate a unit's condition into which symbols hit, and how strongly.

    Implementations must declare ``signal``; it goes into the evidence so a
    result can say whether an element was matched lexically or by annotation.
    """

    signal: ClassVar[str]

    @abstractmethod
    def hits(self, unit: str, ctx: EvalContext) -> HitsBySymbol:
        """Evaluate. Returns symbol_id to all evidence this satisfier produced."""


def collect_term_hits(
    *,
    unit: str,
    signal: str,
    terms: Sequence[Term],
    ctx: EvalContext,
    weight: float,
    fields: Sequence[IndexField] | None,
    resolver: TermResolver | None = None,
) -> HitsBySymbol:
    """Term to expansion to postings to evidence. Shared by lexical-style
    satisfiers.

    Only the **second hop** happens here (canonical term to the project's
    actual spelling). The first hop (`performance` to `cache`/`buffer`) is
    produced at compile time by the same LLM call that splits the query, so
    the `terms` arriving at runtime are already canonical. See
    ``docs/design/09-grounding.md``, section 6.

    Scoring **multiplies**, so each hop attenuates. After an association, an
    abbreviation mapping, and landing in doc rather than name, a piece of
    evidence should rank far below a direct hit on the name.
    """
    allowed = None if fields is None else frozenset(fields)
    found: dict[int, list[_TermHit]] = defaultdict(list)
    resolver = resolver or TermResolver(ctx)

    # Term statistics retain the full index denominator and are shared by
    # all eligible postings for one indexed spelling.
    stats: dict[str, TermInfo | None] = {}
    for term in terms:
        subtoken_hits: dict[tuple[int, IndexField], list[UnitHit]] = defaultdict(list)
        subtoken_stats: dict[tuple[int, IndexField], tuple[float, float]] = {}
        for hit in resolver.resolved_postings(term.value):
            posting, surface = hit.posting, hit.surface
            if allowed is not None and posting.field not in allowed:
                continue
            if surface.target not in stats:
                stats[surface.target] = ctx.postings.term_info(surface.target)
            info = stats[surface.target]
            if info is None or _too_generic(surface, info, ctx):
                continue
            score = (
                weight
                * term.weight
                * surface.score
                * ctx.field_weights.weight(posting.field)
                * info.icf_ratio
            )
            if score < ctx.min_hit_score:
                continue
            evidence = UnitHit(
                unit=unit,
                signal=signal,
                detail=_detail(term, surface),
                field=str(posting.field),
                score=score,
                term_weights=((surface.target.casefold(), score),),
                match_reason=surface.reason,
                origin_symbol_id=posting.symbol_id,
                query_term=term.value,
                projected=False,
            )
            if surface.reason == "subtoken":
                key = posting.symbol_id, posting.field
                subtoken_hits[key].append(evidence)
                total, max_icf = subtoken_stats.get(key, (0.0, 0.0))
                subtoken_stats[key] = total + score, max(max_icf, info.icf_ratio)
            else:
                found[posting.symbol_id].append(_TermHit(evidence))
        # Merge each original term's child pieces once. Applying the cap before
        # noisy-or bounds contribution relative to equally informative exact
        # evidence in this field, including ICF rather than only field weight.
        for (symbol_id, field), hits in subtoken_hits.items():
            total, max_icf = subtoken_stats[(symbol_id, field)]
            cap = (
                ctx.subtoken_cap * weight * term.weight * ctx.field_weights.weight(field) * max_icf
            )
            # Apportion the capped group score to individual landed tokens so
            # cross-unit ranking can remove partial compound overlaps too.
            by_term: dict[str, float] = defaultdict(float)
            token_details: dict[str, list[str]] = defaultdict(list)
            for child in hits:
                for token, contribution in child.term_weights:
                    by_term[token] += contribution
                    token_details[token].append(child.detail)
            scale = min(cap, total) / total if total > 0 else 0.0
            found[symbol_id].append(
                _TermHit(
                    UnitHit(
                        unit=unit,
                        signal=signal,
                        field=str(field),
                        detail="; ".join(hit.detail for hit in hits),
                        score=min(cap, total),
                        term_weights=tuple(
                            (token, value * scale) for token, value in sorted(by_term.items())
                        ),
                        match_reason="subtoken",
                        origin_symbol_id=symbol_id,
                        query_term=term.value,
                        projected=False,
                    ),
                    is_subtoken=True,
                    token_details={t: "; ".join(details) for t, details in token_details.items()},
                )
            )
    if not ctx.dedup_within_unit_terms:
        # Keep historical order and floating-point arithmetic for ablations.
        return {sid: tuple(entry.hit for entry in entries) for sid, entries in found.items()}
    # Keep the original interleaved field order: noisy-or multiplication and
    # readable evidence tie breaks must not drift for independent terms.
    return {
        sid: tuple(_deduplicate_field_hits(entries, min_hit_score=ctx.min_hit_score))
        for sid, entries in found.items()
    }


def _too_generic(surface: Expansion, info: TermInfo, ctx: EvalContext) -> bool:
    """The ICF floor governs **expanded terms only, never the query's own**.

    A correction the benchmark forced. Applying the floor uniformly backfired
    badly at scale: netty has 42221 symbols, `buf` appears in 15.4% of them
    and `allocator` in 3.6%, so both fell below the floor and were discarded
    -- on a query about buffer allocation. `PooledByteBufAllocator` became
    unreachable as a result.

    The floor exists to stop noise from expansion (``docs/design/
    09-grounding.md``, section 7: low-ICF terms do not enter the expansion
    table). It was **never** meant to discard terms the caller asked for.
    A low-ICF query term should be **downweighted** -- `icf_ratio` already
    multiplies into the score -- not **excluded**.
    """
    if surface.reason == _EXACT:
        return False
    return info.icf_ratio < ctx.icf_floor


def _detail(term: Term, surface: Expansion) -> str:
    """Readable evidence: what was hit, and why it counts as a hit."""
    if surface.reason == _EXACT:
        return term.value
    return f"{surface.target}←{term.value}({surface.reason})"

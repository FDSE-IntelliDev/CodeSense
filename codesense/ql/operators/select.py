"""Narrowing operators: filter by attribute, take the top K, filter by degree.

These are the three most common ways to narrow when writing QL by hand (gaps
4 and 5 in ``tests/integration/test_handwritten_queries.py``). Without them a
script falls back to list comprehensions, which cannot reach the evidence or
preserve fragment structure.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from fnmatch import fnmatchcase

from codesense.ql.context import EvalContext
from codesense.ql.frag import Element, Evidence, Frag, UnitHit

__all__ = [
    "boost",
    "cohere",
    "degree",
    "low_priority_kind_multipliers",
    "only",
    "rank_score",
    "score_of",
    "top",
]


def low_priority_kind_multipliers(
    ctx: EvalContext,
    target: Sequence[str] | None = None,
) -> Mapping[str, float] | None:
    """Demote variable/field evidence unless explicitly requested as targets."""
    if ctx.low_priority_kind_weight >= 1.0 or (
        target and {"variable", "field"}.intersection(target)
    ):
        return None
    return {kind: ctx.low_priority_kind_weight for kind in ("variable", "field")}


def boost(
    base: Frag,
    signal: Frag,
    *,
    factor: float = 0.5,
    label: str = "",
    max_boost_ratio: float = 1.0,
) -> Frag:
    """Append bounded auxiliary evidence without changing the base subgraph."""
    for name, value in (("factor", factor), ("max_boost_ratio", max_boost_ratio)):
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise ValueError(f"{name} must be finite and positive")
    shared = base.nodes.keys() & signal.nodes.keys()
    if not shared:
        return base
    # Check every channel, including user-created combined channels, so a
    # generated name never hides a previous increment in Evidence.scores.
    occupied = {hit.unit for item in base.evidence.values() for hit in item.unit_hits}
    channel = f"boost:{label}" if label else "boost:#1"
    serial = 1
    while channel in occupied:
        serial += 1
        channel = f"boost:{label}#{serial}" if label else f"boost:#{serial}"
    scores = {sid: max(0.0, score_of(signal, sid)) for sid in signal.nodes}
    highest = max(scores.values(), default=0.0)
    evidence = dict(base.evidence)
    for sid in sorted(shared):
        base_score = max(0.0, score_of(base, sid))
        ratio = scores[sid] / highest if highest > 0 else 1.0
        delta = min(base_score * factor * ratio, base_score * max_boost_ratio)
        evidence[sid] = base.evidence_for(sid).merge(
            Evidence(
                (
                    UnitHit(
                        channel,
                        "boost",
                        f"auxiliary signal {label or channel}",
                        score=delta,
                    ),
                )
            )
        )
    return Frag(nodes=base.nodes, edges=base.edges, evidence=evidence, witnesses=base.witnesses)


def cohere(
    frag: Frag,
    ctx: EvalContext,
    *,
    seeds: int = 20,
    boost: float | None = None,
    edge: str | Sequence[str] = ("calls", "contains"),
    hops: int | tuple[int, int] = (1, 2),
    _trace: Callable[[str, Callable], Callable] | None = None,
) -> Frag:
    """Raise scored candidates near strong seeds; never replace their evidence.

    The private observer hook keeps existing application progress events without
    coupling QL to an application logger or carrying query-global state.
    """
    from codesense.ql.operators.hop import _normalise_hops, reach

    boost = ctx.cohere_boost if boost is None else boost
    if (
        isinstance(boost, bool)
        or not isinstance(boost, (int, float))
        or not math.isfinite(boost)
        or boost < 0
    ):
        raise ValueError("boost must be finite and non-negative")
    lo, hi = _normalise_hops(hops)
    if boost == 0:
        return frag

    top_op = _trace("top", top) if _trace else top
    seeds_frag = top_op(frag, seeds, dedup_cross_unit=ctx.dedup_cross_unit_terms)
    reach_op = _trace("reach", reach) if _trace else reach
    near = reach_op(seeds_frag, ctx, edge=edge, direction="any", hops=(lo, hi))
    shared = near.nodes.keys() & frag.nodes.keys()
    if not shared:
        return frag
    evidence = dict(frag.evidence)
    # Allocate once across this fragment; scoring also handles later branch
    # merges that reuse the name, by separating evidence signals.
    occupied = {hit.unit for item in evidence.values() for hit in item.unit_hits}
    channel = "coherence"
    serial = 1
    while channel in occupied:
        serial += 1
        channel = f"coherence#{serial}"
    edges = (edge,) if isinstance(edge, str) else edge
    for sid in shared:
        structural = UnitHit(
            unit=channel,
            signal="structural",
            detail=f"within {lo}-{hi} {'/'.join(edges)} hops of a top-{seeds} hit",
            field="graph",
            score=rank_score(frag, sid, dedup_cross_unit=ctx.dedup_cross_unit_terms) * boost,
        )
        evidence[sid] = frag.evidence_for(sid).merge(Evidence(unit_hits=(structural,)))
    return Frag(nodes=frag.nodes, edges=frag.edges, evidence=evidence, witnesses=frag.witnesses)


ELEMENT_KIND_ALIASES = {
    "callable": ("function", "method", "constructor"),
    "type": ("class", "interface", "enum", "record", "annotation_type"),
}
KNOWN_ELEMENT_KINDS = frozenset(
    {
        "file",
        "class",
        "interface",
        "enum",
        "record",
        "annotation_type",
        "function",
        "method",
        "constructor",
        "field",
        "variable",
        *ELEMENT_KIND_ALIASES,
    }
)


def element_kinds(value: str | Sequence[str] | None) -> frozenset[str] | None:
    """Expand aggregate aliases; individual kinds retain their exact meaning."""
    kinds = _as_set(value)
    return (
        None
        if kinds is None
        else frozenset(
            concrete for kind in kinds for concrete in ELEMENT_KIND_ALIASES.get(kind, (kind,))
        )
    )


def only(
    frag: Frag,
    *,
    kind: str | Sequence[str] | None = None,
    file: str | Sequence[str] | None = None,
    language: str | None = None,
    where: Callable[[Element], bool] | None = None,
) -> Frag:
    """Narrow by element attributes.

    Conditions combine with **and**. Passing ``None`` disables a condition,
    which differs from passing an empty sequence -- that filters everything
    out, being an explicitly empty condition.

    ``where`` is the escape hatch for anything the named conditions cannot
    express, but prefer the named ones: a compiler can analyse them and the
    evidence can record them.
    """
    kinds = element_kinds(kind)
    raw_files = _as_set(file)
    files = None if raw_files is None else tuple(_path(pattern) for pattern in raw_files)

    def keep(element: Element) -> bool:
        if kinds is not None and element.kind not in kinds:
            return False
        if files is not None and not any(_file_matches(_path(element.file), p) for p in files):
            return False
        if language is not None and element.language != language:
            return False
        return not (where is not None and not where(element))

    return frag.induced(sid for sid, element in frag.nodes.items() if keep(element))


def rank_score(
    frag: Frag,
    symbol_id: int,
    *,
    by: str | None = None,
    dedup_cross_unit: bool = False,
    kind_multipliers: Mapping[str, float] | None = None,
) -> float:
    """Ranking policy over immutable evidence; raw per-unit reads stay unchanged."""
    evidence = frag.evidence_for(symbol_id)
    if by is not None:
        return evidence.scores.get(by, 0.0)
    lexical, structural = evidence.score_channels()
    if dedup_cross_unit and len(lexical) > 1:
        total = _deduplicated_lexical_score(evidence, lexical)
    else:
        total = sum(lexical.values())
    # Structural increments were computed on the deduplicated base already.
    total += sum(structural.values())
    if kind_multipliers and symbol_id in frag.nodes:
        total *= kind_multipliers.get(frag.nodes[symbol_id].kind, 1.0)
    return total


def _deduplicated_lexical_score(evidence: Evidence, scores: Mapping[str, float]) -> float:
    """Keep the strongest unit first, apportion later units to unseen index terms."""
    parts: dict[str, list[tuple[tuple[str, str], float]]] = defaultdict(list)
    for hit in evidence.unit_hits:
        if hit.unit not in scores or hit.signal == Evidence.COMBINED or hit.is_structural:
            continue
        for token, weight in hit.term_weights or ((hit.detail.casefold(), hit.score),):
            parts[hit.unit].append(((token.casefold(), hit.field), weight))
    seen: set[tuple[str, str]] = set()
    total = 0.0
    for unit in sorted(scores, key=lambda name: (-scores[name], name)):
        items = parts.get(unit, ())
        weight = sum(value for _, value in items)
        novel = sum(value for key, value in items if key not in seen)
        total += scores[unit] * (novel / weight if weight > 0 else 1.0)
        seen.update(key for key, _ in items)
    return total


def top(
    frag: Frag,
    n: int,
    *,
    by: str | None = None,
    dedup_cross_unit: bool = False,
    kind_multipliers: Mapping[str, float] | None = None,
) -> Frag:
    """Take the top n by score.

    ``by`` selects which unit's score to rank on; without it, the sum across
    units is used. Ranking needs to read evidence, which is why this is an
    operator rather than a `sorted()` in the script -- scripts cannot reach
    the evidence structure.

    Ties break on ascending symbol id so results are reproducible.
    """
    if n < 0:
        raise ValueError(f"top() needs a non-negative n, got {n}")
    ordered = sorted(
        frag.nodes,
        key=lambda sid: (
            -rank_score(
                frag,
                sid,
                by=by,
                dedup_cross_unit=dedup_cross_unit,
                kind_multipliers=kind_multipliers,
            ),
            sid,
        ),
    )
    return frag.induced(ordered[:n])


def score_of(frag: Frag, symbol_id: int, by: str | None = None) -> float:
    """One node's score. With ``by=None``, the sum across all units."""
    scores = frag.evidence_for(symbol_id).scores
    return scores.get(by, 0.0) if by is not None else sum(scores.values())


def degree(
    frag: Frag,
    ctx: EvalContext,
    *,
    edge: str | Sequence[str] | None = "calls",
    min_in: int | None = None,
    max_in: int | None = None,
    min_out: int | None = None,
    max_out: int | None = None,
) -> Frag:
    """Narrow by degree in the graph.

    Degree is measured over the **whole graph**, not within the fragment --
    "this function is called from many places" is about its standing in the
    codebase, not among the current candidates.

    The parameters are ``min_in``/``max_in`` rather than the draft's
    ``in_``/``out``: the latter needed a trailing underscore to dodge a
    keyword and could not express a range.

    Typical uses: ``degree(frag, ctx, max_in=0)`` for entry points,
    ``degree(frag, ctx, min_in=20)`` for widely called utilities.
    """
    kinds = None if edge is None else tuple(_as_set(edge) or ())

    def keep(symbol_id: int) -> bool:
        if min_in is None and max_in is None and min_out is None and max_out is None:
            return True
        incoming = len(ctx.edges.in_edges(symbol_id, kinds=kinds))
        outgoing = len(ctx.edges.out_edges(symbol_id, kinds=kinds))
        return _within(incoming, min_in, max_in) and _within(outgoing, min_out, max_out)

    return frag.induced(sid for sid in frag.nodes if keep(sid))


def _within(value: int, low: int | None, high: int | None) -> bool:
    return (low is None or value >= low) and (high is None or value <= high)


def _as_set(value: str | Sequence[str] | None) -> frozenset[str] | None:
    if value is None:
        return None
    return frozenset([value] if isinstance(value, str) else value)


def _path(value: str) -> str:
    """Use the same path separator for Windows-shaped queries and indexed paths."""
    return value.replace("\\", "/").removeprefix("./")


def _file_matches(path: str, pattern: str) -> bool:
    """Match globs or full path segments, never suffixes inside a basename."""
    if "*" in pattern or "?" in pattern:
        return fnmatchcase(path, pattern)
    if path == pattern:
        return True
    if not pattern:
        return False
    # Trailing slash requires descendants; other fragments may also identify a
    # complete directory or basename. Segment boundaries exclude self.py/elf.py.
    needle = pattern.strip("/")
    haystack = "/" + path.strip("/") + ("" if pattern.endswith("/") else "/")
    return f"/{needle}/" in haystack

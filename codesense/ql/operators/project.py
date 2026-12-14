"""Exact one-hop graph projection with an append-only evidence trail."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import replace

from codesense.ql.context import EvalContext
from codesense.ql.frag import Element, Evidence, Frag, UnitHit
from codesense.ql.operators.select import element_kinds

__all__ = ["project"]

_BACKWARD_FANOUT_EDGES = frozenset({"calls", "references", "imports"})


def _project_evidence(evidence: Evidence, scale: float = 1.0) -> Evidence:
    """Carry source evidence across a graph edge, marking every hit as projected."""
    if not evidence.unit_hits:
        return evidence
    if scale >= 1.0:
        if all(hit.projected for hit in evidence.unit_hits):
            return evidence
        return Evidence(
            unit_hits=tuple(
                hit if hit.projected else replace(hit, projected=True) for hit in evidence.unit_hits
            ),
            verdicts=evidence.verdicts,
        )
    return Evidence(
        unit_hits=tuple(
            replace(
                hit,
                score=hit.score * scale,
                term_weights=tuple((token, weight * scale) for token, weight in hit.term_weights),
                projected=True,
            )
            for hit in evidence.unit_hits
        ),
        verdicts=evidence.verdicts,
    )


def project(
    src: Frag,
    ctx: EvalContext,
    *,
    edge: str | Sequence[str] = "in_file",
    direction: str = "forward",
    kind: str | Sequence[str] | None = None,
    include_self: bool = False,
    min_confidence: float = 0.0,
) -> Frag:
    """Project source nodes across exactly one indexed graph edge.

    The returned fragment is node-only. Source evidence is carried to each
    projected node, while a zero-score graph hit records the edge witness.
    """
    if direction not in {"forward", "backward"}:
        raise ValueError("direction must be 'forward' or 'backward'")
    kinds = (edge,) if isinstance(edge, str) else tuple(edge)
    wanted = element_kinds(kind)
    decay = float(ctx.project_backward_decay)
    pivot = float(ctx.project_hub_fanout_pivot)
    damping_enabled = direction == "backward" and (decay < 1.0 or pivot > 0.0)
    nodes: dict[int, Element] = {}
    evidence: dict[int, Evidence] = {}

    for source_id in sorted(src.nodes):
        src_ev = src.evidence_for(source_id)
        if include_self and (wanted is None or src.nodes[source_id].kind in wanted):
            nodes[source_id] = src.nodes[source_id]
            evidence[source_id] = evidence.get(source_id, Evidence()).merge(src_ev)
        selected = (
            ctx.edges.out_edges(source_id, kinds=kinds, min_confidence=min_confidence)
            if direction == "forward"
            else ctx.edges.in_edges(source_id, kinds=kinds, min_confidence=min_confidence)
        )
        targets_by_kind: dict[str, set[int]] = {}
        if damping_enabled:
            # Count distinct physical callers before the output kind filter.
            # Per-kind degrees make mixed and separate projections equivalent.
            for relation in selected:
                if relation.kind in _BACKWARD_FANOUT_EDGES:
                    targets_by_kind.setdefault(relation.kind, set()).add(relation.source_id)
        scaled_by_kind: dict[str, Evidence] = {}
        projected_unscaled: Evidence | None = None
        for relation in selected:
            target_id = relation.target_id if direction == "forward" else relation.source_id
            target = ctx.symbols.get(target_id)
            if target is None or (wanted is not None and target.kind not in wanted):
                continue
            if damping_enabled and relation.kind in _BACKWARD_FANOUT_EDGES:
                # Each source/kind allocates scaled hits once, even for a hub.
                if relation.kind not in scaled_by_kind:
                    fanout = len(targets_by_kind[relation.kind])
                    hub_scale = (
                        1.0 / math.sqrt(fanout / pivot) if pivot > 0.0 and fanout > pivot else 1.0
                    )
                    scaled_by_kind[relation.kind] = _project_evidence(src_ev, decay * hub_scale)
                carried_ev = scaled_by_kind[relation.kind]
            elif target_id == source_id:
                carried_ev = src_ev
            else:
                if projected_unscaled is None:
                    projected_unscaled = _project_evidence(src_ev, 1.0)
                carried_ev = projected_unscaled
            graph_hit = UnitHit(
                unit="projection",
                signal="graph",
                detail=f"{direction} {relation.kind} via {relation.provenance}",
                field=relation.kind,
                score=0.0,
                span=relation.site,
                match_reason=direction,
                origin_symbol_id=source_id,
                projected=False,
            )
            carried = carried_ev.merge(Evidence(unit_hits=(graph_hit,)))
            nodes[target_id] = target
            evidence[target_id] = evidence.get(target_id, Evidence()).merge(carried)
    return Frag(nodes=nodes, evidence=evidence)

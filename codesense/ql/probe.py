"""Deterministic, bounded index evidence for a semantic retrieval brief.

This module takes only QL dataclasses. Model schemas and application-level
fallbacks belong above QL, and a missing graph edge is never negative proof.
"""

from __future__ import annotations

import math
import re
from collections import Counter

from codesense.ql.combine import combine
from codesense.ql.context import EvalContext
from codesense.ql.frag import Evidence, Frag
from codesense.ql.operators.select import cohere, low_priority_kind_multipliers, rank_score
from codesense.ql.operators.unit import _scored
from codesense.ql.probe_model import (
    AnchorGraphDigest,
    BaseCandidatePreview,
    ConceptProbe,
    GraphEvidence,
    LandedSurface,
    ProbeConcept,
    ProbeConfig,
    ProbeInput,
    ProbeReport,
    ProbeTerm,
    TermProbe,
)
from codesense.ql.satisfiers.base import collect_term_hits
from codesense.ql.term_resolution import TermResolver, _path_priority
from codesense.ql.unit import QueryUnit, Term

__all__ = [
    "AnchorGraphDigest",
    "BaseCandidatePreview",
    "ConceptProbe",
    "GraphEvidence",
    "LandedSurface",
    "ProbeConcept",
    "ProbeConfig",
    "ProbeInput",
    "ProbeReport",
    "ProbeTerm",
    "TermProbe",
    "probe_brief",
]


def _collect(terms, name, ctx, resolver):
    """Use the canonical satisfier filtering/capping kernel with one shared resolver."""
    return collect_term_hits(
        unit=name,
        signal="lexical",
        terms=tuple(Term(t.value, source=t.source, weight=t.weight) for t in terms),
        ctx=ctx,
        weight=0.5,
        fields=None,
        resolver=resolver,
    )


def _fragment(terms, name, ctx, resolver):
    """Build the same one-satisfier evidence as match without a fresh resolver."""
    hits = _collect(terms, name, ctx, resolver)
    nodes = ctx.symbols.get_many(hits)
    unit = QueryUnit(name)
    return Frag(
        nodes=nodes,
        evidence={
            sid: Evidence(
                unit_hits=_scored(
                    unit, hits[sid], [combine("noisy_or", [h.score for h in hits[sid]])]
                )
            )
            for sid in nodes
        },
    )


def _probe_term(term, ctx, resolver, config):
    raw = resolver.resolved_postings(term.value)
    hits = _collect((term,), "probe:term", ctx, resolver)
    nodes = ctx.symbols.get_many(hits)
    eligible = len(nodes)
    icf = (
        max(0.0, math.log(ctx.population / eligible) / math.log(ctx.population))
        if eligible and ctx.population > 1
        else 0.0
    )
    accepted = {
        (sid, h.field, token) for sid in nodes for h in hits[sid] for token, _ in h.term_weights
    }
    surfaces = {}
    best = None
    best_fields = {}
    for resolved in raw:
        p, s = resolved.posting, resolved.surface
        if (p.symbol_id, str(p.field), s.target.casefold()) not in accepted:
            continue
        best = s if best is None or _path_priority(s) < _path_priority(best) else best
        surface_key = s.target, s.reason
        if surface_key not in surfaces:
            # term_info computes df by scanning postings in the memory store;
            # never repeat that work for every symbol in the same surface.
            info = ctx.postings.term_info(s.target)
            if info:
                surfaces[surface_key] = LandedSurface(s.target, s.reason, info.df, info.icf_ratio)
        field_rank = {"name": 0, "signature": 1, "doc": 2}.get(str(p.field), 3)
        best_fields[p.symbol_id] = min(field_rank, best_fields.get(p.symbol_id, 3))
    examples = ()
    if 0 < eligible <= config.example_max_df and icf >= config.example_min_icf:
        examples = tuple(
            sorted(
                nodes.values(),
                key=lambda e: (
                    best_fields.get(e.symbol_id, 3),
                    e.kind in {"file", "variable", "field"},
                    e.symbol_id,
                ),
            )[: config.max_examples_per_term]
        )
    reason = best.reason if best else "miss"
    status = reason if reason in {"exact", "normalized", "subtoken", "miss"} else "expanded"
    selectivity = (
        "miss"
        if not eligible
        else "high"
        if icf >= 0.65
        else "medium"
        if icf >= 0.34
        else "generic"
    )
    return TermProbe(
        term.value,
        len({h.posting.symbol_id for h in raw}),
        eligible,
        icf,
        status,
        selectivity,
        tuple(sorted(surfaces.values(), key=lambda s: (-s.icf_ratio, s.target, s.reason))),
        examples,
    )


def _graph_digest(ordered, base, pool, ctx, config, reasons):
    """Read each anchor direction once, preserving actual edge orientation."""
    anchors, files_seen, kinds_seen = [], set(), set()
    candidates = [base.nodes[sid] for sid in ordered if base.nodes[sid].kind != "file"]
    if len(candidates) > config.max_graph_anchors:
        reasons.append("graph_anchors")
    # First cover diverse files/kinds, then fill remaining slots in rank order.
    for diverse in (True, False):
        for e in candidates:
            if len(anchors) >= config.max_graph_anchors:
                break
            if e in anchors or (diverse and e.file in files_seen and e.kind in kinds_seen):
                continue
            anchors.append(e)
            files_seen.add(e.file)
            kinds_seen.add(e.kind)
    result, used = [], 0
    allowed = ("contains", "calls", "references", "extends", "implements", "overrides")
    for anchor in anchors:
        evidence, skipped = [], []
        for direction in ("out", "in"):
            edges = (ctx.edges.out_edges if direction == "out" else ctx.edges.in_edges)(
                anchor.symbol_id, kinds=allowed
            )
            if len(edges) > config.max_edges_scanned_per_dir:
                skipped.append(f"{direction}:hub({len(edges)})")
                reasons.append("hub_edges")
                continue
            groups = {}
            for edge in edges:
                other_id = edge.target_id if direction == "out" else edge.source_id
                other = ctx.symbols.get(other_id)
                if other is None:
                    continue
                source, target = (anchor, other) if direction == "out" else (other, anchor)
                item = GraphEvidence(
                    source,
                    edge.kind,
                    direction,
                    target,
                    round(edge.confidence, 2),
                    other_id in pool,
                )
                groups.setdefault(edge.kind, []).append((item, other))
            for kind in sorted(groups):
                rows = sorted(
                    groups[kind],
                    key=lambda row: (
                        not row[0].in_probe_pool,
                        -row[0].confidence,
                        row[1].kind in {"variable", "field", "file"},
                        row[1].symbol_id,
                    ),
                )
                if len(rows) > config.max_neighbors_per_group:
                    reasons.append("neighbors_per_group")
                for item, _ in rows[: config.max_neighbors_per_group]:
                    if used >= config.max_total_neighbors:
                        reasons.append("total_neighbors")
                        break
                    evidence.append(item)
                    used += 1
        result.append(AnchorGraphDigest(anchor, tuple(evidence), tuple(skipped)))
    return tuple(result)


def probe_brief(
    probe_input: ProbeInput, ctx: EvalContext, config: ProbeConfig | None = None
) -> ProbeReport:
    """Probe bounded terms, reuse canonical scoring and annotate all omitted work."""
    config = config or ProbeConfig()
    resolver = TermResolver(ctx)
    reasons = []
    terms = {}
    ranked_terms = sorted(
        (
            (concept.role != "core", term)
            for concept in probe_input.concepts
            for term in concept.terms
        ),
        key=lambda pair: (pair[0], -pair[1].weight, pair[1].value.casefold(), pair[1].value),
    )
    for _, term in ranked_terms:
        key = term.value.casefold()
        previous = terms.get(key)
        if previous is None or previous.weight < term.weight:
            terms[key] = term
    selected = dict(list(terms.items())[: min(config.max_brief_terms, config.max_total_terms)])
    if len(selected) < len(terms):
        reasons.append("brief_terms")
    table = tuple(_probe_term(t, ctx, resolver, config) for t in selected.values())
    stopwords = frozenset(
        [
            "a",
            "an",
            "the",
            "find",
            "where",
            "how",
            "which",
            "what",
            "is",
            "are",
            "to",
            "of",
            "for",
            "and",
            "or",
            "in",
            "on",
            "with",
            "from",
            "does",
            "do",
            "these",
            "those",
            "this",
            "that",
        ]
    )
    query_terms = {}
    for token in re.findall(r"[^\W\d]\w*", probe_input.query):
        key = token.casefold()
        if len(token) >= 2 and key not in stopwords and key not in terms:
            query_terms.setdefault(key, token)
    remaining = max(0, config.max_total_terms - len(selected))
    if len(query_terms) > remaining:
        reasons.append("query_probe_terms")
    unlisted = [
        _probe_term(ProbeTerm(t, 1.0), ctx, resolver, config)
        for t in list(query_terms.values())[:remaining]
    ]
    unlisted = sorted(
        (t for t in unlisted if t.eligible_df and t.eligible_icf >= config.example_min_icf),
        key=lambda t: (-t.eligible_icf, t.value.casefold(), t.value),
    )
    if len(unlisted) > config.max_unlisted_query_terms:
        reasons.append("unlisted_query_terms")
    if any(
        config.max_examples_per_term < t.eligible_df <= config.example_max_df
        and t.eligible_icf >= config.example_min_icf
        for t in (*table, *unlisted[: config.max_unlisted_query_terms])
    ):
        reasons.append("term_examples")
    concepts, core, pool = [], {}, set()
    for concept in probe_input.concepts:
        local = tuple(t for t in concept.terms if t.value.casefold() in selected)
        frag = _fragment(local, "probe:" + concept.name, ctx, resolver)
        pool.update(frag.nodes)
        concepts.append(
            ConceptProbe(
                concept.name,
                concept.role,
                len(frag),
                tuple(sorted(Counter(e.kind for e in frag.nodes.values()).items())),
                len(local) < len(concept.terms),
            )
        )
        if concept.role == "core":
            for term in local:
                key = term.value.casefold()
                if key not in core or core[key].weight < term.weight:
                    core[key] = term
    base = cohere(_fragment(tuple(core.values()), "probe:base", ctx, resolver), ctx)
    options = {
        "dedup_cross_unit": ctx.dedup_cross_unit_terms,
        "kind_multipliers": low_priority_kind_multipliers(ctx, probe_input.target),
    }
    scores = {sid: rank_score(base, sid, **options) for sid in base.nodes}
    ordered = sorted(base.nodes, key=lambda sid: (-scores[sid], sid))[:20]
    if len(ordered) > config.max_base_candidates:
        reasons.append("base_preview")
    previews = tuple(
        BaseCandidatePreview(
            i,
            sid,
            base.nodes[sid].kind,
            base.nodes[sid].name,
            base.nodes[sid].file,
            scores[sid],
            tuple(
                dict.fromkeys(
                    token
                    for h in base.evidence_for(sid).unit_hits
                    if h.signal == "lexical"
                    for token, _ in h.term_weights
                )
            )[:2],
        )
        for i, sid in enumerate(ordered[: config.max_base_candidates], 1)
    )
    graph = _graph_digest(ordered, base, pool, ctx, config, reasons)
    return ProbeReport(
        table,
        tuple(unlisted[: config.max_unlisted_query_terms]),
        tuple(concepts),
        previews,
        tuple(sorted(Counter(base.nodes[sid].kind for sid in ordered).items())),
        graph,
        not base,
        not base,
        bool(reasons),
        tuple(reasons),
        config,
        all_concepts_zero_hits=not pool,
    )

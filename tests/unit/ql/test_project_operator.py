"""Tests for exact, evidence-preserving one-hop projection."""

from __future__ import annotations

import pytest

from codesense.ql import Edge, Element, Evidence, Frag, UnitHit
from codesense.ql.context import EvalContext
from codesense.ql.operators import project, score_of
from codesense.ql.store import (
    InMemoryEdgeStore,
    InMemoryExpansionTable,
    InMemoryPostingIndex,
    InMemorySymbolStore,
)


def scored(unit: str, score: float) -> Evidence:
    return Evidence((UnitHit(unit, Evidence.COMBINED, "match", score=score),))


def make_element(symbol_id: int, name: str, kind: str, file: str) -> Element:
    return Element(symbol_id=symbol_id, name=name, kind=kind, file=file, span=(1, 2))


@pytest.fixture
def ctx() -> EvalContext:
    elements = (
        make_element(1, "create", "method", "Controller.java"),
        make_element(2, "update", "method", "Controller.java"),
        make_element(3, "other", "method", "Other.java"),
        make_element(10, "Controller.java", "file", "Controller.java"),
        make_element(11, "Other.java", "file", "Other.java"),
        make_element(20, "PageRequest", "class", "PageRequest.java"),
        make_element(30, "Worker", "class", "Worker.java"),
        make_element(31, "Port", "interface", "Port.java"),
    )
    edges = (
        Edge(1, 10, "in_file", site=(10, 11), provenance="parser", confidence=1.0),
        Edge(2, 10, "in_file", site=(20, 21), provenance="parser", confidence=0.9),
        Edge(3, 11, "in_file", site=(30, 31), provenance="parser", confidence=0.4),
        Edge(1, 20, "references", provenance="resolver", confidence=0.8),
        Edge(2, 20, "calls", provenance="resolver", confidence=0.8),
        Edge(30, 31, "implements", provenance="adapter", confidence=0.7),
    )
    return EvalContext(
        symbols=InMemorySymbolStore(elements),
        postings=InMemoryPostingIndex({}, total_symbols=len(elements)),
        expansion=InMemoryExpansionTable({}),
        edges=InMemoryEdgeStore(edges),
    )


def test_projects_methods_to_their_file_and_keeps_scores(ctx: EvalContext) -> None:
    source = Frag(nodes=ctx.symbols.get_many((1,)), evidence={1: scored("query", 0.8)})

    result = project(source, ctx, edge="in_file", kind="file")

    assert [element.name for element in result] == ["Controller.java"]
    assert score_of(result, 10) == pytest.approx(0.8)
    assert any(hit.signal == "graph" for hit in result.evidence_for(10).unit_hits)


def test_same_unit_uses_strongest_contained_match_not_file_size(ctx: EvalContext) -> None:
    source = Frag(
        nodes=ctx.symbols.get_many((1, 2)),
        evidence={1: scored("query", 0.8), 2: scored("query", 0.4)},
    )

    result = project(source, ctx, edge="in_file", kind="file")

    assert score_of(result, 10) == pytest.approx(0.8)


def test_backward_projection_follows_incoming_edges(ctx: EvalContext) -> None:
    page_request = Frag(nodes=ctx.symbols.get_many((20,)))

    result = project(page_request, ctx, edge="references", direction="backward")

    assert set(result.nodes) == {1}


def test_min_confidence_filters_low_confidence_edges(ctx: EvalContext) -> None:
    source = Frag(nodes=ctx.symbols.get_many((3,)))

    result = project(source, ctx, edge="in_file", kind="file", min_confidence=0.5)

    assert not result


def test_kind_filter_excludes_disallowed_targets(ctx: EvalContext) -> None:
    source = Frag(nodes=ctx.symbols.get_many((1,)))

    result = project(source, ctx, edge=["in_file", "references"], kind="file")

    assert set(result.nodes) == {10}


def test_projection_accepts_several_edge_kinds(ctx: EvalContext) -> None:
    page_request = Frag(nodes=ctx.symbols.get_many((20,)))

    result = project(page_request, ctx, edge=["references", "calls"], direction="backward")

    assert set(result.nodes) == {1, 2}


def test_projects_adapter_relation_in_both_directions(ctx: EvalContext) -> None:
    worker = Frag(nodes=ctx.symbols.get_many((30,)))
    port = Frag(nodes=ctx.symbols.get_many((31,)))

    assert set(project(worker, ctx, edge="implements", direction="forward").nodes) == {31}
    assert set(project(port, ctx, edge="implements", direction="backward").nodes) == {30}


def test_include_self_is_opt_in_and_respects_kind(ctx: EvalContext) -> None:
    file_frag = Frag(nodes=ctx.symbols.get_many((10,)))

    assert 10 not in project(file_frag, ctx, kind="file").nodes
    assert 10 in project(file_frag, ctx, kind="file", include_self=True).nodes


def test_empty_input_projects_to_empty_fragment(ctx: EvalContext) -> None:
    assert not project(Frag(), ctx)


def test_invalid_direction_is_rejected(ctx: EvalContext) -> None:
    with pytest.raises(ValueError, match="direction must be 'forward' or 'backward'"):
        project(Frag(), ctx, direction="sideways")


def damping_context(edges, **controls):
    elements = [make_element(100, "anchor", "method", "A.java")]
    elements += [
        make_element(i, f"caller{i}", "method" if i <= 2 else "function", "A.java")
        for i in range(1, 31)
    ]
    return EvalContext(
        InMemorySymbolStore(elements),
        InMemoryPostingIndex({}, total_symbols=len(elements)),
        InMemoryExpansionTable({}),
        InMemoryEdgeStore(edges),
        **controls,
    )


def damping_source(ctx):
    return Frag(
        nodes=ctx.symbols.get_many((100,)),
        evidence={
            100: Evidence(
                (
                    UnitHit(
                        "q",
                        "lexical",
                        "anchor",
                        field="name",
                        score=1.0,
                        term_weights=(("anchor", 1.0),),
                    ),
                    UnitHit("q", Evidence.COMBINED, "combined", score=1.0),
                )
            )
        },
    )


@pytest.mark.parametrize("edge", ["calls", "references", "imports"])
def test_backward_dependency_projection_applies_base_decay_below_hub_pivot(edge):
    ctx = damping_context([Edge(i, 100, edge) for i in (1, 2)])
    source = damping_source(ctx)
    result = project(source, ctx, edge=edge, direction="backward", include_self=True)
    assert score_of(result, 100) == 1.0
    for i in (1, 2):
        assert score_of(result, i) == 0.85
        assert result.evidence_for(i).unit_hits[0].term_weights == (("anchor", 0.85),)
    # One scaled immutable hit is reused across targets of the same edge kind.
    assert result.evidence_for(1).unit_hits[0] is result.evidence_for(2).unit_hits[0]
    assert source.evidence_for(100).unit_hits[0].score == 1.0


def test_backward_hub_projection_applies_sqrt_fanout_damping():
    ctx = damping_context([Edge(i, 100, "calls") for i in range(1, 21)])
    result = project(damping_source(ctx), ctx, edge="calls", direction="backward", kind="method")
    assert set(result.nodes) == {1, 2}
    assert [score_of(result, i) for i in result.nodes] == [0.425, 0.425]


def test_duplicate_edges_to_same_caller_count_once_in_fanout():
    edges = [Edge(i, 100, "calls", site=(site, site)) for i in (1, 2) for site in range(10)]
    ctx = damping_context(edges)
    result = project(damping_source(ctx), ctx, edge="calls", direction="backward")
    assert [score_of(result, i) for i in result.nodes] == [0.85, 0.85]


@pytest.mark.parametrize(
    "edge,direction",
    [
        (edge, direction)
        for edge in ("in_file", "contains", "implements", "extends", "overrides")
        for direction in ("forward", "backward")
    ]
    + [(edge, "forward") for edge in ("calls", "references", "imports")],
)
def test_non_damped_edges_and_forward_direction_remain_unattenuated(edge, direction):
    relation = Edge(100, 1, edge) if direction == "forward" else Edge(1, 100, edge)
    ctx = damping_context((relation,))
    assert score_of(project(damping_source(ctx), ctx, edge=edge, direction=direction), 1) == 1.0


def test_mixed_edge_backward_projection_matches_union_of_separate_projections():
    from codesense.ql.operators import rank_score

    edges = [Edge(i, 100, "calls") for i in range(1, 21)]
    edges += [Edge(i, 100, "references") for i in range(1, 11)]
    edges += [Edge(30, 100, "contains")]
    ctx = damping_context(edges)
    source = damping_source(ctx)
    both = project(source, ctx, edge=("calls", "references"), direction="backward")
    separate = project(source, ctx, edge="calls", direction="backward") | project(
        source, ctx, edge="references", direction="backward"
    )
    for i in both.nodes:
        assert rank_score(both, i, dedup_cross_unit=True) == rank_score(
            separate, i, dedup_cross_unit=True
        )
    mixed = project(source, ctx, edge=("contains", "references"), direction="backward")
    assert score_of(mixed, 30) == 1.0
    assert score_of(mixed, 1) == pytest.approx(0.85 / 2**0.5)


def test_disabling_project_damping_restores_legacy_unattenuated_scores():
    ctx = damping_context(
        [Edge(i, 100, "calls") for i in range(1, 21)],
        project_backward_decay=1.0,
        project_hub_fanout_pivot=0.0,
    )
    result = project(damping_source(ctx), ctx, edge="calls", direction="backward")
    assert all(score_of(result, i) == 1.0 for i in result.nodes)


def test_convergent_structural_evidence_through_damped_project_does_not_double_count():
    ctx = damping_context((Edge(100, 100, "calls"),))
    source = damping_source(ctx)
    source = Frag(
        nodes=source.nodes,
        evidence={
            100: source.evidence_for(100).merge(
                Evidence((UnitHit("coherence", "structural", "same", score=0.20),))
            )
        },
    )
    merged = source | project(source, ctx, edge="calls", direction="backward")
    assert merged.evidence_for(100).score_channels()[1] == {"coherence": 0.20}
    assert score_of(merged, 100) == 1.20


def test_same_structural_signature_from_sibling_sources_takes_max_at_owner(ctx):
    from codesense.ql.operators import boost

    # The signature policy deliberately does not encode a source symbol ID:
    # independent siblings with the same channel/description also take max.
    source = Frag(
        nodes=ctx.symbols.get_many((1, 2)), evidence={1: scored("q", 1.0), 2: scored("q", 0.25)}
    )
    signal = Frag(nodes=source.nodes, evidence={1: scored("sig", 1.0), 2: scored("sig", 1.0)})
    weighted = boost(source, signal, factor=1.0, label="shared")
    owner = project(weighted, ctx, edge="in_file")
    structural = owner.evidence_for(10).score_channels()[1]
    assert structural == {"boost:shared": 1.0}
    raw = [hit.score for hit in owner.evidence_for(10).unit_hits if hit.is_structural]
    assert raw == [1.0, 0.25]  # Both origins remain visible in the evidence trail.

    left = boost(source.induced((1,)), signal, factor=1.0, label="left")
    right = boost(source.induced((2,)), signal, factor=1.0, label="right")
    separate = project(left | right, ctx, edge="in_file")
    assert separate.evidence_for(10).score_channels()[1] == {"boost:left": 1.0, "boost:right": 0.25}

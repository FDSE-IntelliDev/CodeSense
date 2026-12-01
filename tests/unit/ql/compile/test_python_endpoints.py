"""Module imports and references share physical roles without widening hard anchors."""

from dataclasses import replace

import pytest

from codesense.ql import Edge, Element, Frag
from codesense.ql.compile.spec import normalise_kinds, normalise_target
from codesense.ql.context import EvalContext
from codesense.ql.store import (
    InMemoryEdgeStore,
    InMemoryExpansionTable,
    InMemoryPostingIndex,
    InMemorySymbolStore,
)


def context():
    elements = [
        Element(i, str(i), "function" if i < 10 else "file", f"{i}.py", (1, 2))
        for i in (1, 2, 3, 10, 20, 30)
    ]
    return EvalContext(
        InMemorySymbolStore(elements),
        InMemoryPostingIndex({}, total_symbols=3),
        InMemoryExpansionTable({}),
        InMemoryEdgeStore(
            (
                Edge(1, 10, "in_file"),
                Edge(2, 20, "in_file"),
                Edge(3, 30, "in_file"),
                Edge(10, 20, "imports"),
                Edge(10, 2, "imports"),
                Edge(1, 2, "references"),
                Edge(3, 20, "references"),
            )
        ),
        declaration_count=3,
    )


def test_python_targets_include_functions_and_globals():
    assert normalise_kinds(["function"]) == ("function", "method", "constructor")
    assert normalise_target("function") == ("function", "method", "constructor")
    assert normalise_target("method") == ("method", "constructor")
    assert normalise_target("variable") == ("variable", "field")


@pytest.mark.parametrize(
    "edge",
    [("imports", "references"), ("references", "imports"), ("imports", "references", "imports")],
)
def test_mixed_hard_edges_do_not_expand_reference_anchor(edge):
    from codesense.ql.compile.relation_endpoints import resolve_result_endpoint

    ctx = context()
    anchor = Frag(nodes=ctx.symbols.get_many((2,)))
    assert set(resolve_result_endpoint(anchor, ctx, result_side="source", edge=edge).nodes) == {
        1,
        10,
    }
    source = Frag(nodes=ctx.symbols.get_many((1,)))
    assert set(
        resolve_result_endpoint(source, ctx, result_side="target", edge=("imports",)).nodes
    ) == {2, 20}
    file = Frag(nodes=ctx.symbols.get_many((10,)))
    assert set(
        resolve_result_endpoint(file, ctx, result_side="target", edge=("imports",)).nodes
    ) == {2, 20}


def test_soft_relations_include_module_targets_in_shared_strata():
    from codesense.ql.compile.relation_endpoints import (
        logical_destinations,
        relation_endpoint_strata,
    )

    ctx = context()
    for edge in ("imports", "references"):
        strata = relation_endpoint_strata((1,), (2,), ctx, (edge,))
        matched = [s for s in strata if 10 in s.source_ids and 20 in s.destination_ids]
        assert len(matched) == 1
        assert logical_destinations(matched[0], (20,)) == {2}
        assert matched[0].source_population == matched[0].destination_population == 3


@pytest.mark.parametrize("edge", [("imports",), ("imports", "references")])
def test_import_result_plan_and_generated_script_share_endpoint_rules(edge):
    from codesense.ql import IndexField
    from codesense.ql.compile import EvalUnit, Plan, QuerySpec, ResolveResultRelation, to_script
    from codesense.ql.store import Posting
    from tests.unit.ql.compile.test_emit import run_script, weighted_unit

    ctx = context()
    ctx = replace(
        ctx,
        postings=InMemoryPostingIndex({"anchor": [Posting(2, IndexField.NAME)]}, total_symbols=3),
        edges=InMemoryEdgeStore(
            (
                Edge(1, 10, "in_file"),
                Edge(2, 20, "in_file"),
                Edge(3, 30, "in_file"),
                Edge(10, 20, "imports"),
                Edge(1, 2, "references"),
                Edge(3, 20, "references"),
            )
        ),
    )
    unit = weighted_unit("resolve_result_endpoint", "anchor", 1.0)
    execution = Plan(
        steps=(EvalUnit(unit, seed=True), ResolveResultRelation(unit.name, "source", edge))
    )
    script = to_script(execution, QuerySpec(query="importers", units=(unit,)))
    expected = {10} if edge == ("imports",) else {1, 10}
    assert set(execution.run(ctx).current.nodes) == expected
    assert run_script(script, ctx) == expected

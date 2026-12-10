"""Unit tests for the planner and cost estimation.

The focus is **ordering** -- the one place the compiler optimises.
"""

from __future__ import annotations

import importlib
from collections.abc import Sequence
from dataclasses import replace

import pytest

from codesense.ql import Edge, Element, Evidence, Frag, IndexField, UnitHit
from codesense.ql.compile import (
    Boost,
    Cohere,
    EvalUnit,
    Intent,
    Narrow,
    ProjectTarget,
    QuerySpec,
    ResolveResultRelation,
    ResultRelation,
    estimate_unit,
    plan,
)
from codesense.ql.compile.partition import partition
from codesense.ql.compile.plan import State
from codesense.ql.compile.spec import normalise_hops, normalise_kinds, normalise_target
from codesense.ql.compile.validate import relation_lift, validate_relations
from codesense.ql.context import EvalContext
from codesense.ql.satisfiers import LexicalSatisfier
from codesense.ql.store import (
    InMemoryEdgeStore,
    InMemoryExpansionTable,
    InMemoryPostingIndex,
    InMemorySymbolStore,
    Posting,
)
from codesense.ql.unit import QueryUnit, Term

TOTAL = 1000


@pytest.mark.parametrize("name", ["normal", "coherence", "boost:lexical"])
def test_planned_cohere_channels_cannot_collide_with_lexical_unit_names(name):
    from codesense.ql.operators import eval_unit, rank_score

    ctx = make_context({"source": [1], "neighbor": [2]}, (Edge(1, 2, "calls"),))
    units = [
        QueryUnit(n, satisfiers=(LexicalSatisfier(terms=(Term(t),), weight=w),))
        for n, t, w in (("source", "source", 1.0), (name, "neighbor", 0.9))
    ]
    frag = eval_unit(units[0], ctx) | eval_unit(units[1], ctx)
    state = State(current=frag)
    Cohere(seeds=1).apply(ctx, state)
    assert rank_score(state.current, 2, dedup_cross_unit=True) == pytest.approx(1.08)
    Narrow(limit=1).apply(ctx, state)
    assert set(state.current.nodes) == {2}


@pytest.mark.parametrize("boost", [0.2, 0.6])
def test_cohere_step_writes_coherence_evidence_using_context_boost_without_mutating_boosted(boost):
    ctx = replace(make_context({}, (Edge(1, 2, "calls"),)), cohere_boost=boost)
    frag = Frag(
        nodes={i: ctx.symbols.get(i) for i in (1, 2)},
        evidence={
            1: Evidence(unit_hits=(UnitHit("q", "lexical", "a", score=0.8),)),
            2: Evidence(unit_hits=(UnitHit("q", "lexical", "b", score=0.4),)),
        },
    )
    state = State(current=frag, boosted={1})
    Cohere(seeds=1).apply(ctx, state)
    assert state.boosted == {1}
    assert state.current.evidence_for(2).scores["coherence"] == pytest.approx(0.4 * boost)


@pytest.mark.parametrize(
    "dedup,weight,target,winner",
    [
        (True, 0.5, (), 2),
        (False, 1.0, (), 1),
        (True, 0.5, ("variable",), 1),
    ],
)
def test_narrow_uses_dedup_and_kind_multipliers_and_exempts_explicit_variable_target(
    dedup, weight, target, winner
):
    ctx = replace(make_context({}), dedup_cross_unit_terms=dedup, low_priority_kind_weight=weight)
    frag = Frag(
        nodes={
            1: Element(1, "v", "variable", "a.py", (1, 1)),
            2: Element(2, "f", "function", "a.py", (2, 3)),
        },
        evidence={
            1: Evidence(
                unit_hits=tuple(
                    UnitHit(u, "lexical", "a", score=0.4, field="name", term_weights=(("a", 0.4),))
                    for u in ("one", "two")
                )
            ),
            2: Evidence(unit_hits=(UnitHit("one", "lexical", "b", score=0.3),)),
        },
    )
    state = State(current=frag)
    Narrow(limit=1, target=target).apply(ctx, state)
    assert set(state.current.nodes) == {winner}


@pytest.mark.parametrize("kind", ["variable", "field"])
def test_planner_preserves_explicit_variable_and_field_targets_before_intent_narrow(kind):
    ctx = make_context({"wanted": range(1, 62), "other": range(62, 122)})
    ctx = replace(
        ctx,
        cohere_boost=0,
        symbols=InMemorySymbolStore(
            [
                replace(e, kind=kind if e.symbol_id < 62 else "function")
                for e in ctx.symbols.get_many(range(1, TOTAL + 1)).values()
            ]
        ),
    )
    query = QuerySpec(
        query="q",
        units=(
            QueryUnit(
                "q",
                satisfiers=(
                    LexicalSatisfier(
                        terms=(
                            Term("wanted", weight=0.8),
                            Term("other", weight=0.6),
                        )
                    ),
                ),
            ),
        ),
        target=(kind,),
        concept="relevant",
        limit=20,
    )
    execution = plan(query, ctx)
    result = execution.run(ctx).current
    assert len(result) == 20
    assert all(e.kind == kind for e in result.nodes.values())
    assert all(step.target == query.target for step in execution.steps if isinstance(step, Narrow))
    from codesense.ql.compile import to_script

    namespace = {"ctx": ctx}
    exec(to_script(execution, query), namespace)
    assert namespace["answer"].evidence == result.evidence
    assert set(namespace["answer"].nodes) == set(result.nodes)


def make_context(
    postings: dict[str, int | Sequence[int]],
    edges: tuple[Edge, ...] = (),
    *,
    file_count: int = 0,
    declaration_count: int | None = None,
) -> EvalContext:
    """``postings`` gives how many symbols each term matches."""
    built: dict[str, list[Posting]] = {}
    for term, count_or_ids in postings.items():
        symbol_ids = range(1, count_or_ids + 1) if isinstance(count_or_ids, int) else count_or_ids
        built[term] = [Posting(i, IndexField.NAME) for i in symbol_ids]
    declarations = [
        Element(symbol_id=i, name=f"s{i}", kind="method", file="A.java", span=(1, 2))
        for i in range(1, TOTAL + 1)
    ]
    files = [
        Element(
            symbol_id=TOTAL + i,
            name=f"F{i}.java",
            kind="file",
            file=f"F{i}.java",
            span=(1, 2),
        )
        for i in range(1, file_count + 1)
    ]
    population = TOTAL if declaration_count is None else declaration_count
    return EvalContext(
        symbols=InMemorySymbolStore([*declarations, *files]),
        postings=InMemoryPostingIndex(built, total_symbols=population),
        expansion=InMemoryExpansionTable({}),
        edges=InMemoryEdgeStore(edges),
        declaration_count=declaration_count,
    )


def spec(**overrides: object) -> QuerySpec:
    payload: dict[str, object] = {
        "query": "q",
        "units": [
            {"name": "wide", "terms": ["common"]},
            {"name": "narrow", "terms": ["rare"]},
        ],
    }
    payload.update(overrides)
    return QuerySpec.from_dict(payload)


class TestEstimate:
    def test_size_can_be_estimated_without_executing(self) -> None:
        """From the df in the inverted index -- the premise that makes
        ordering optimisable."""
        ctx = make_context({"rare": 10})
        unit = spec().units[1]
        assert estimate_unit(unit, ctx).rows == pytest.approx(10, abs=1)

    def test_several_terms_union_under_independence(self) -> None:
        ctx = make_context({"a": 100, "b": 100})
        unit = QuerySpec.from_dict(
            {"query": "q", "units": [{"name": "u", "terms": ["a", "b"]}]}
        ).units[0]
        # 1000·(1 − 0.9²) = 190
        assert 150 < estimate_unit(unit, ctx).rows < 220

    def test_a_term_with_no_hits_contributes_no_size(self) -> None:
        ctx = make_context({})
        unit = spec().units[0]
        assert estimate_unit(unit, ctx).rows == 0

    def test_context_without_an_injected_declaration_count_counts_all_elements(self) -> None:
        assert make_context({}).population == TOTAL

    def test_union_estimate_uses_declaration_population(self) -> None:
        ctx = make_context({"common": 100}, file_count=200, declaration_count=TOTAL)
        state = State(projected=500)
        assert EvalUnit(spec().units[0]).estimate(ctx, state).rows == 550

    def test_multi_term_estimate_uses_declaration_population(self) -> None:
        ctx = make_context({"a": 100, "b": 100}, file_count=200, declaration_count=TOTAL)
        unit = QuerySpec.from_dict(
            {"query": "q", "units": [{"name": "u", "terms": ["a", "b"]}]}
        ).units[0]

        assert estimate_unit(unit, ctx).rows == 190

    def test_partition_hub_ratio_uses_declaration_population(self) -> None:
        ctx = make_context(
            {
                "hub": tuple(range(1, 261)),
                "a1": tuple(range(1, 31)),
                "a2": tuple(range(1, 31)),
                "b1": tuple(range(100, 131)),
                "b2": tuple(range(100, 131)),
            },
            file_count=200,
            declaration_count=TOTAL,
        )

        assert len(partition(["hub", "a1", "a2", "b1", "b2"], ctx)) == 2


class TestOrdering:
    def test_the_narrowest_unit_goes_first(self) -> None:
        """The sooner the working set shrinks, the cheaper every later
        step."""
        ctx = make_context({"common": 400, "rare": 10})
        steps = plan(spec(), ctx).steps
        assert isinstance(steps[0], EvalUnit)
        assert steps[0].unit.name == "narrow"
        assert steps[0].seed

    def test_only_a_unit_matching_nearly_the_whole_table_is_dropped(self) -> None:
        """The threshold is high for a reason: 0.5 dropped the only unit
        containing the answer."""
        ctx = make_context({"common": 980, "rare": 10})
        planned = plan(spec(), ctx)
        assert [s.unit.name for s in planned.steps if isinstance(s, EvalUnit)] == ["narrow"]
        assert any("dropping unit" in why for why in planned.reasoning)

    def test_a_merely_broad_unit_is_kept_but_down_weighted(self) -> None:
        """Covering half is not useless -- down-weighting suffices, and
        dropping costs the answers."""
        ctx = make_context({"common": 500, "rare": 10})
        names = [s.unit.name for s in plan(spec(), ctx).steps if isinstance(s, EvalUnit)]
        assert set(names) == {"narrow", "wide"}

    def test_the_narrowest_is_kept_when_all_are_too_broad(self) -> None:
        """All being broad is no reason to emit an empty plan."""
        ctx = make_context({"common": 900, "rare": 800})
        planned = plan(spec(), ctx)
        assert any(isinstance(s, EvalUnit) for s in planned.steps)

    def test_file_nodes_do_not_dilute_planner_specificity(self) -> None:
        ctx = make_context({"common": 900, "rare": 10}, file_count=200, declaration_count=TOTAL)
        planned = plan(spec(), ctx)

        assert ctx.symbols.count() == 1200
        assert any("'wide' (est. 900 rows, 90%" in why for why in planned.reasoning)

    def test_intent_always_comes_last(self) -> None:
        ctx = make_context({"common": 100, "rare": 10})
        steps = plan(spec(concept="decide whether it is relevant"), ctx).steps
        assert isinstance(steps[-1], Intent)

    def test_narrowing_happens_before_intent(self) -> None:
        """It costs thousands of lookups, so its input must be capped
        first."""
        ctx = make_context({"common": 100, "rare": 10})
        steps = plan(spec(concept="judge"), ctx).steps
        assert isinstance(steps[-2], Narrow)
        assert steps[-2].limit is not None

    def test_no_intent_step_without_a_concept(self) -> None:
        ctx = make_context({"common": 100, "rare": 10})
        assert not any(isinstance(s, Intent) for s in plan(spec(), ctx).steps)

    def test_file_target_projects_before_the_public_result_limit(self) -> None:
        ctx = make_context(
            {"rare": (1,)},
            (Edge(1, TOTAL + 1, "in_file"),),
            file_count=1,
        )

        steps = plan(spec(target=["file"], limit=1), ctx).steps

        assert isinstance(steps[-2], ProjectTarget)
        assert isinstance(steps[-1], Narrow)
        assert steps[-1].limit == 1

    def test_file_target_follows_intent_and_precedes_the_public_limit(self) -> None:
        ctx = make_context(
            {"rare": (1,)},
            (Edge(1, TOTAL + 1, "in_file"),),
            file_count=1,
        )

        steps = plan(spec(target="file", concept="judge", limit=1), ctx).steps

        assert isinstance(steps[-4], Narrow)
        assert steps[-4].limit == 60
        assert isinstance(steps[-3], Intent)
        assert isinstance(steps[-2], ProjectTarget)
        assert isinstance(steps[-1], Narrow)
        assert steps[-1].limit == 1

    def test_file_target_execution_returns_only_files(self) -> None:
        ctx = make_context(
            {"rare": (1,)},
            (Edge(1, TOTAL + 1, "in_file"),),
            file_count=1,
        )

        current = plan(spec(target=["file"]), ctx).run(ctx).current

        assert {element.kind for element in current} == {"file"}


class TestGraphDirection:
    def test_boost_labels_distinguish_reversible_and_typed_relations(self) -> None:
        assert "left <-> right" in Boost("left", "right", edge=("calls",)).label
        assert "left -> right" in Boost("left", "right", edge=("references",)).label

    def test_starts_from_the_smaller_side(self) -> None:
        """`hop` costs scale linearly with the number of seeds."""
        ctx = make_context({"common": 400, "rare": 10}, (Edge(1, 2, "calls"),))
        planned = plan(spec(graph=[{"src": "wide", "dst": "narrow"}]), ctx)
        boosts = [s for s in planned.steps if isinstance(s, Boost)]
        assert boosts[0].src_name == "narrow"
        assert any("reversed" in why for why in planned.reasoning)

    def test_the_direction_is_kept_when_the_sides_are_close_in_size(self) -> None:
        ctx = make_context({"common": 100, "rare": 90}, (Edge(1, 2, "calls"),))
        planned = plan(spec(graph=[{"src": "wide", "dst": "narrow"}]), ctx)
        boosts = [s for s in planned.steps if isinstance(s, Boost)]
        assert boosts[0].src_name == "wide"

    @pytest.mark.parametrize(
        "edge",
        [
            ["imports"],
            ["in_file"],
            ["references"],
            ["calls", "imports"],
        ],
    )
    def test_typed_endpoint_roles_are_not_reversed_for_asymmetric_units(
        self, edge: list[str]
    ) -> None:
        ctx = make_context({"common": 400, "rare": 10})

        planned = plan(
            spec(graph=[{"src": "wide", "dst": "narrow", "edge": edge}]),
            ctx,
        )
        boost = next(step for step in planned.steps if isinstance(step, Boost))

        assert boost.src_name == "wide"
        assert boost.dst_name == "narrow"
        assert not any("constraint reversed" in why for why in planned.reasoning)

    def test_a_graph_constraint_is_skipped_when_its_unit_was_dropped(self) -> None:
        ctx = make_context({"common": 980, "rare": 10}, (Edge(1, 2, "calls"),))
        planned = plan(spec(graph=[{"src": "wide", "dst": "narrow"}]), ctx)
        assert not any(isinstance(s, Boost) for s in planned.steps)
        assert any("skipping constraint" in why for why in planned.reasoning)

    def test_relation_validation_uses_declaration_population(self) -> None:
        ctx = make_context(
            {"left": 1, "right": 2},
            (Edge(1, 2, "calls"),),
            file_count=200,
            declaration_count=TOTAL,
        )

        lift, _ = relation_lift(["left"], ["right"], ctx)

        assert lift == pytest.approx(500_000)


class TestExecution:
    @staticmethod
    def _relation_context(edges: tuple[Edge, ...]) -> EvalContext:
        elements = [
            Element(1, "source", "method", "Source.java", (1, 2)),
            Element(2, "related", "method", "Related.java", (1, 2)),
            Element(3, "competitor", "method", "Other.java", (1, 2)),
            Element(10, "Source.java", "file", "Source.java", (1, 4)),
            Element(11, "Related.java", "file", "Related.java", (1, 4)),
            Element(12, "Other.java", "file", "Other.java", (1, 4)),
        ]
        return EvalContext(
            symbols=InMemorySymbolStore(elements),
            postings=InMemoryPostingIndex({}, total_symbols=3),
            expansion=InMemoryExpansionTable({}),
            edges=InMemoryEdgeStore(edges),
            declaration_count=3,
        )

    @staticmethod
    def _frag(ctx: EvalContext, *symbol_ids: int) -> Frag:
        return Frag(nodes=ctx.symbols.get_many(symbol_ids))

    @staticmethod
    def _ranked_frag(ctx: EvalContext) -> Frag:
        from codesense.ql import Evidence, Frag, UnitHit

        return Frag(
            nodes=ctx.symbols.get_many((2, 3)),
            evidence={
                2: Evidence(unit_hits=(UnitHit("q", "combined", "", score=0.7),)),
                3: Evidence(unit_hits=(UnitHit("q", "combined", "", score=0.9),)),
            },
        )

    def test_imports_boosts_logical_destination_and_changes_narrow_ranking(self) -> None:
        ctx = self._relation_context((Edge(1, 10, "in_file"), Edge(10, 2, "imports")))
        accepted, rejected = validate_relations(
            [("src", "dst", ("imports",))],
            {"src": ["source"], "dst": ["related"]},
            EvalContext(
                symbols=ctx.symbols,
                postings=InMemoryPostingIndex(
                    {
                        "source": [Posting(1, IndexField.NAME)],
                        "related": [Posting(2, IndexField.NAME)],
                    },
                    total_symbols=3,
                ),
                expansion=ctx.expansion,
                edges=ctx.edges,
                declaration_count=3,
            ),
        )
        state = State(
            units={"src": self._frag(ctx, 1), "dst": self._frag(ctx, 2, 3)},
            current=self._ranked_frag(ctx),
        )

        assert accepted and not rejected
        Boost("src", "dst", edge=("imports",), hops=(1, 1)).apply(ctx, state)
        Narrow(limit=1).apply(ctx, state)

        assert state.boosted == {2}
        assert set(state.current.nodes) == {2}

    def test_in_file_maps_reached_file_back_to_destination_declaration(self) -> None:
        ctx = self._relation_context(
            (Edge(1, 10, "in_file"), Edge(2, 10, "in_file"), Edge(3, 11, "in_file"))
        )
        state = State(
            units={"src": self._frag(ctx, 1), "dst": self._frag(ctx, 2, 3)},
            current=self._frag(ctx, 2, 3),
        )

        Boost("src", "dst", edge=("in_file",), hops=(1, 1)).apply(ctx, state)

        assert state.boosted == {2}

    def test_import_derived_reference_starts_from_source_owner_file(self) -> None:
        ctx = self._relation_context((Edge(1, 10, "in_file"), Edge(10, 2, "references")))
        state = State(
            units={"src": self._frag(ctx, 1), "dst": self._frag(ctx, 2, 3)},
            current=self._frag(ctx, 2, 3),
        )

        Boost("src", "dst", edge=("references",), hops=(1, 1)).apply(ctx, state)

        assert state.boosted == {2}

    def test_mixed_calls_and_imports_union_both_endpoint_roles(self) -> None:
        ctx = self._relation_context(
            (
                Edge(1, 10, "in_file"),
                Edge(1, 2, "calls"),
                Edge(10, 3, "imports"),
            )
        )
        state = State(
            units={"src": self._frag(ctx, 1), "dst": self._frag(ctx, 2, 3)},
            current=self._frag(ctx, 2, 3),
        )

        Boost("src", "dst", edge=("calls", "imports"), hops=(1, 1)).apply(ctx, state)

        assert state.boosted == {2, 3}

    def test_legacy_boost_keeps_historical_any_direction_semantics(self) -> None:
        ctx = self._relation_context((Edge(1, 2, "calls"),))
        state = State(
            units={"smaller": self._frag(ctx, 2), "larger": self._frag(ctx, 1)},
            current=self._frag(ctx, 1, 2),
        )

        Boost("smaller", "larger", edge=("calls",), hops=(1, 1)).apply(ctx, state)

        assert state.boosted == {1}

    def test_file_projection_projects_boosts_before_final_narrow(self) -> None:
        from codesense.ql.operators import score_of

        ctx = self._relation_context((Edge(2, 11, "in_file"), Edge(3, 12, "in_file")))
        state = State(current=self._ranked_frag(ctx), boosted={2})

        ProjectTarget(("file",)).apply(ctx, state)

        assert set(state.current.nodes) == {11, 12}
        assert state.boosted == {11}
        assert score_of(state.current, 11) == pytest.approx(0.7)
        Narrow(limit=1).apply(ctx, state)
        assert set(state.current.nodes) == {11}

    def test_file_projection_keeps_empty_boost_state_empty(self) -> None:
        ctx = self._relation_context((Edge(2, 11, "in_file"),))
        state = State(current=self._frag(ctx, 2), boosted=set())

        ProjectTarget(("file",)).apply(ctx, state)

        assert set(state.current.nodes) == {11}
        assert not state.boosted

    def test_non_file_projection_preserves_matching_boosted_elements(self) -> None:
        ctx = self._relation_context(())
        state = State(current=self._frag(ctx, 2, 3), boosted={2})

        ProjectTarget(("method",)).apply(ctx, state)

        assert set(state.current.nodes) == {2, 3}
        assert state.boosted == {2}

    def test_non_file_target_filters_without_graph_projection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctx = self._relation_context(())
        state = State(current=self._frag(ctx, 2, 3), boosted={2})

        def unexpected_projection(*args: object, **kwargs: object) -> Frag:
            raise AssertionError("non-file targets must not traverse in_file edges")

        plan_module = importlib.import_module("codesense.ql.compile.plan")
        monkeypatch.setattr(plan_module, "project", unexpected_projection)

        ProjectTarget(("method",)).apply(ctx, state)

        assert set(state.current.nodes) == {2, 3}
        assert state.boosted == {2}

    def test_mixed_target_unions_direct_elements_and_owner_files(self) -> None:
        ctx = self._relation_context((Edge(2, 11, "in_file"), Edge(3, 12, "in_file")))
        state = State(current=self._frag(ctx, 2, 3), boosted={2})

        ProjectTarget(("method", "file")).apply(ctx, state)

        assert set(state.current.nodes) == {2, 3, 11, 12}
        assert state.boosted == {2, 11}

    def test_result_relation_resolves_the_requested_side_before_file_target(self) -> None:
        ctx = self._relation_context(
            (Edge(2, 3, "references"), Edge(2, 11, "in_file"), Edge(3, 12, "in_file"))
        )
        anchor = self._frag(ctx, 3)
        state = State(units={"page_request": anchor}, current=anchor)

        ResolveResultRelation("page_request", "source", ("references",)).apply(ctx, state)
        ProjectTarget(("file",)).apply(ctx, state)

        assert set(state.current.nodes) == {11}

    def test_result_relation_with_no_real_edge_returns_an_empty_fragment(self) -> None:
        ctx = self._relation_context(())
        anchor = self._frag(ctx, 3)
        state = State(units={"page_request": anchor}, current=anchor)

        ResolveResultRelation("page_request", "source", ("references",)).apply(ctx, state)

        assert not state.current

    def test_planner_resolves_result_relation_before_coherence_and_target(self) -> None:
        ctx = make_context({"rare": (1,), "common": (2,)})

        steps = plan(
            spec(
                result_relation=ResultRelation(
                    unit="narrow", result_side="source", edge=("references",)
                ),
                target="file",
            ),
            ctx,
        ).steps

        resolved = next(
            i for i, step in enumerate(steps) if isinstance(step, ResolveResultRelation)
        )
        coherence = next(i for i, step in enumerate(steps) if isinstance(step, Cohere))
        target = next(i for i, step in enumerate(steps) if isinstance(step, ProjectTarget))
        assert resolved < coherence < target

    def test_planner_never_drops_the_hard_result_relation_anchor(self) -> None:
        ctx = make_context({"common": 950, "rare": 1})

        steps = plan(
            spec(
                result_relation=ResultRelation(
                    unit="wide", result_side="source", edge=("references",)
                )
            ),
            ctx,
        ).steps

        evaluated = {step.unit.name for step in steps if isinstance(step, EvalUnit)}
        assert "wide" in evaluated

    def test_units_union_rather_than_intersect(self) -> None:
        """Intersection kills the answers -- units land on different
        elements."""
        ctx = make_context({"common": 100, "rare": 10})
        state = plan(spec(), ctx).run(ctx)
        assert len(state.current) > 10

    def test_a_dry_run_can_skip_intent(self) -> None:
        ctx = make_context({"common": 100, "rare": 10})
        state = plan(spec(concept="judge"), ctx).run(ctx, skip=(Intent,))
        assert any(t.skipped == "skipped (dry run)" for t in state.trace)

    def test_the_trace_records_prediction_and_reality(self) -> None:
        ctx = make_context({"common": 100, "rare": 10})
        state = plan(spec(), ctx).run(ctx)
        assert all(t.estimated >= 0 and t.actual >= 0 for t in state.trace if not t.skipped)

    def test_the_plan_can_be_printed(self) -> None:
        ctx = make_context({"common": 100, "rare": 10})
        text = plan(spec(concept="judge"), ctx).explain(ctx)
        assert "execution plan" in text and "intent" in text


class TestSpecRobustness:
    """The spec comes from an LLM, so the invariants must be enforced here."""

    def test_a_single_hop_value(self) -> None:
        assert normalise_hops([2]) == (1, 2)

    def test_hops_left_empty(self) -> None:
        assert normalise_hops([]) == (1, 2)

    def test_hops_given_as_an_integer(self) -> None:
        assert normalise_hops(3) == (3, 3)

    def test_reversed_hop_bounds_are_corrected(self) -> None:
        assert normalise_hops([3, 1]) == (1, 3)

    def test_class_maps_to_interface_and_enum(self) -> None:
        """When the model says class it means interfaces too -- without the
        mapping, results are silently lost."""
        assert "interface" in normalise_kinds(["class"])

    def test_method_maps_to_constructor(self) -> None:
        assert "constructor" in normalise_kinds(["method"])

    def test_an_unknown_kind_is_kept_as_is(self) -> None:
        assert normalise_kinds(["widget"]) == ("widget",)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("file", ("file",)),
            ("class", ("class",)),
            ("type", ("class", "interface", "enum", "record", "annotation_type")),
            ("function", ("function", "method", "constructor")),
            (
                ["FILE", "function", "file", "method", "unknown"],
                ("file", "function", "method", "constructor"),
            ),
            (None, ()),
        ],
    )
    def test_target_normalises_supported_result_kinds(
        self, raw: object, expected: tuple[str, ...]
    ) -> None:
        payload = {
            "query": "q",
            "units": [{"name": "a", "terms": ["x"]}],
        }
        if raw is not None:
            payload["target"] = raw

        assert QuerySpec.from_dict(payload).target == expected

    def test_unknown_result_targets_are_ignored(self) -> None:
        assert normalise_target(["widget", 3, None]) == ()

    def test_duplicate_unit_names_raise(self) -> None:
        with pytest.raises(ValueError, match="duplicate"):
            QuerySpec.from_dict(
                {
                    "query": "q",
                    "units": [{"name": "a", "terms": ["x"]}, {"name": "a", "terms": ["y"]}],
                }
            )

    def test_a_graph_constraint_naming_an_unknown_unit_raises(self) -> None:
        with pytest.raises(ValueError, match="unknown units"):
            QuerySpec.from_dict(
                {
                    "query": "q",
                    "units": [{"name": "a", "terms": ["x"]}],
                    "graph": [{"src": "a", "dst": "missing"}],
                }
            )

    def test_a_unit_with_no_executable_condition_raises(self) -> None:
        with pytest.raises(ValueError, match="no executable condition"):
            QuerySpec.from_dict({"query": "q", "units": [{"name": "a"}]})

    def test_no_units_raises(self) -> None:
        with pytest.raises(ValueError, match="at least one unit"):
            QuerySpec.from_dict({"query": "q", "units": []})

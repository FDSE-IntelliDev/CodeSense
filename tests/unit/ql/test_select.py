"""Unit tests for `only` / `top` / `degree`."""

from __future__ import annotations

import pytest

from codesense.ql import Edge, Element, Evidence, Frag, UnitHit
from codesense.ql.context import EvalContext
from codesense.ql.operators import degree, only, score_of, top
from codesense.ql.store import (
    InMemoryEdgeStore,
    InMemoryExpansionTable,
    InMemoryPostingIndex,
    InMemorySymbolStore,
)


def make_element(symbol_id: int, **overrides: object) -> Element:
    defaults: dict[str, object] = {
        "symbol_id": symbol_id,
        "name": f"s{symbol_id}",
        "kind": "method",
        "file": "A.java",
        "span": (1, 2),
        "language": "java",
    }
    return Element(**{**defaults, **overrides})  # type: ignore[arg-type]


def make_frag(*elements: Element, scores: dict[int, dict[str, float]] | None = None) -> Frag:
    return Frag(
        nodes={e.symbol_id: e for e in elements},
        evidence={
            sid: Evidence(
                tuple(
                    UnitHit(unit=unit, signal="lexical", detail="x", score=value)
                    for unit, value in units.items()
                )
            )
            for sid, units in (scores or {}).items()
        },
    )


def make_context(edges: tuple[Edge, ...] = ()) -> EvalContext:
    return EvalContext(
        symbols=InMemorySymbolStore([]),
        postings=InMemoryPostingIndex({}, total_symbols=100),
        expansion=InMemoryExpansionTable({}),
        edges=InMemoryEdgeStore(edges),
    )


def test_eval_context_validates_project_damping_parameters():
    from dataclasses import replace

    ctx = make_context()
    assert ctx.project_backward_decay == 0.85
    assert ctx.project_hub_fanout_pivot == 5.0
    for key, values in {
        "project_backward_decay": (1.0, 0.01),
        "project_hub_fanout_pivot": (0.0, 10.0),
    }.items():
        for value in values:
            assert getattr(replace(ctx, **{key: value}), key) == value
    for key, values in {
        "project_backward_decay": (0, -0.5, 1.01, True, float("nan"), float("inf"), "0.85"),
        "project_hub_fanout_pivot": (-1, False, float("nan"), float("inf"), "5"),
    }.items():
        for value in values:
            with pytest.raises(ValueError, match=key):
                replace(ctx, **{key: value})


def test_boost_preserves_base_nodes_and_caps_normalized_increment():
    from codesense.ql.operators import boost

    base = make_frag(make_element(1), make_element(2), scores={1: {"q": 0.8}, 2: {"q": 0.4}})
    signal = make_frag(make_element(1), make_element(3), scores={1: {"s": 100}, 3: {"s": 100}})
    result = boost(base, signal, factor=2, max_boost_ratio=0.5)
    assert result.nodes == base.nodes and result.edges == base.edges
    assert score_of(result, 1) == pytest.approx(1.2)
    assert score_of(result, 2) == score_of(base, 2)
    assert boost(base, Frag()).evidence == base.evidence
    for bad in (0, -1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            boost(base, signal, factor=bad)
        with pytest.raises(ValueError):
            boost(base, signal, max_boost_ratio=bad)


def test_boost_channel_never_collides_with_combined_unit_named_boost():
    from codesense.ql.operators import boost

    base = Frag(
        nodes={1: make_element(1)},
        evidence={
            1: Evidence(
                tuple(
                    UnitHit(name, Evidence.COMBINED, "q", score=0.2)
                    for name in ("boost", "boost:#1", "boost:label")
                )
            )
        },
    )
    signal = make_frag(make_element(1))
    result = boost(boost(base, signal), signal, label="label")
    assert len(result.evidence_for(1).scores) == 5
    assert score_of(result, 1) == pytest.approx(0.6 * 1.5 * 1.5)


def test_boost_works_with_unscored_reach_signal():
    from codesense.ql.operators import boost

    base = make_frag(make_element(1), scores={1: {"q": 0.8}})
    assert score_of(boost(base, make_frag(make_element(1))), 1) == pytest.approx(1.2)


def test_cohere_operator_matches_legacy_lexical_coherence():
    from dataclasses import replace

    from codesense.ql.operators import cohere
    from codesense.search import _cohere

    frag = make_frag(make_element(1), make_element(2), scores={1: {"q": 0.8}, 2: {"q": 0.4}})
    ctx = replace(
        make_context((Edge(1, 2, "calls"),)), symbols=InMemorySymbolStore(frag.nodes.values())
    )
    result = cohere(frag, ctx, seeds=1)
    assert result.nodes == frag.nodes and result.evidence == _cohere(frag, ctx, seeds=1).evidence
    assert score_of(result, 1) == 0.8
    assert score_of(result, 2) == pytest.approx(0.48)


def test_cohere_integer_hops_means_exact_distance():
    from dataclasses import replace

    from codesense.ql.operators import cohere

    frag = make_frag(
        make_element(1),
        make_element(2),
        make_element(3),
        scores={1: {"q": 0.9}, 2: {"q": 0.4}, 3: {"q": 0.6}},
    )
    ctx = replace(
        make_context((Edge(1, 2, "calls"), Edge(2, 3, "calls"))),
        symbols=InMemorySymbolStore(frag.nodes.values()),
    )
    result = cohere(frag, ctx, seeds=1, hops=2)
    assert score_of(result, 2) == 0.4
    assert score_of(result, 3) == pytest.approx(0.72)
    assert result.evidence == cohere(frag, ctx, seeds=1, hops=(2, 2)).evidence


@pytest.mark.parametrize("bad", [True, False, -1, float("nan"), float("inf"), "0.6"])
def test_cohere_validates_boost_even_when_no_candidates(bad):
    from codesense.ql.operators import cohere

    with pytest.raises(ValueError, match="boost"):
        cohere(Frag(), make_context(), boost=bad)


def test_cohere_zero_boost_disables_weighting():
    from dataclasses import replace

    from codesense.ql.operators import cohere

    frag = make_frag(make_element(1), scores={1: {"q": 0.8}})
    ctx = replace(make_context(), symbols=InMemorySymbolStore(frag.nodes.values()))
    result = cohere(frag, ctx, hops=0, boost=0)
    assert result.evidence == frag.evidence


@pytest.mark.parametrize(
    "left,right,expected",
    [
        ("title", "title", 0.5),
        ("indexer", "index", 0.5),
        ("job_backend", "job_backend", 0.325),
        ("job_backend", "job", 0.5 + 0.325 / 2),
        ("job", "job_backend", 0.5 + 0.325 / 2),
        ("job_backend", "job_worker", 0.325 + 0.325 / 2),
        ("solr", "http", 1.0),
    ],
)
def test_rank_score_deduplicates_exact_expansion_and_subtoken_hits_from_real_match(
    left, right, expected
):
    from codesense.ql import IndexField
    from codesense.ql.operators import match, rank_score
    from codesense.ql.store import Expansion, Posting
    from tests.unit.ql.test_unit_eval import make_context as indexed_context

    ctx = indexed_context(
        postings={
            term: [Posting(1, IndexField.NAME)]
            for term in ("title", "index", "job", "backend", "worker", "solr", "http")
        },
        expansion={"indexer": [Expansion("index", 0.8, "prefix")]},
    )
    first = match(left, ctx, name="a")
    second = match(right, ctx, name="b")
    frag = first | second
    assert rank_score(frag, 1, dedup_cross_unit=True) == pytest.approx(expected)
    assert rank_score(frag, 1) == pytest.approx(score_of(first, 1) + score_of(second, 1))
    for hit in frag.evidence_for(1).unit_hits:
        if hit.signal == "lexical":
            assert sum(w for _, w in hit.term_weights) == pytest.approx(hit.score)


def test_rank_score_does_not_double_deduplicate_coherence():
    from dataclasses import replace

    from codesense.ql import IndexField
    from codesense.ql.operators import cohere, match, rank_score
    from codesense.ql.store import Posting
    from tests.unit.ql.test_unit_eval import make_context as indexed_context

    ctx = replace(
        indexed_context(postings={"title": [Posting(1, IndexField.NAME)]}),
        edges=InMemoryEdgeStore((Edge(1, 2, "calls"),)),
    )
    base = match("title", ctx, name="a") | match("title", ctx, name="b")
    # hops=0 supports the sole seed; the test isolates scoring from topology.
    result = cohere(base, ctx, hops=0, boost=0.15)
    assert rank_score(result, 1, dedup_cross_unit=True) == pytest.approx(0.575)
    assert score_of(base, 1) == 1.0


def test_rank_score_classifies_channels_by_signal_and_preserves_merged_projected_increments():
    from dataclasses import replace

    from codesense.ql import IndexField
    from codesense.ql.operators import cohere, match, project, rank_score
    from codesense.ql.store import Posting
    from tests.unit.ql.test_unit_eval import make_context as indexed_context

    ctx = indexed_context(postings={"title": [Posting(1, IndexField.NAME)]})
    lexical = match("title", ctx, name="coherence") | match("title", ctx, name="boost:user")
    assert rank_score(lexical, 1, dedup_cross_unit=True) == pytest.approx(0.5)
    ctx = replace(
        ctx,
        edges=InMemoryEdgeStore([Edge(1, 2, "in_file")]),
        symbols=InMemorySymbolStore([make_element(1), make_element(2, kind="file")]),
    )
    structural = cohere(match("title", ctx, name="ordinary"), ctx, hops=0, boost=0.2)
    # Another branch may reuse an operator's allocated channel after the call.
    merged = structural | lexical
    assert score_of(merged, 1) == pytest.approx(1.6)
    assert rank_score(merged, 1, dedup_cross_unit=True) == pytest.approx(0.6)
    files = project(merged, ctx, edge="in_file", kind="file")
    assert rank_score(files, 2, dedup_cross_unit=True) == pytest.approx(0.6)


def test_rank_score_applies_kind_multipliers_without_deleting_nodes():
    from codesense.ql.operators import rank_score

    frag = make_frag(
        make_element(1, kind="variable"),
        make_element(2, kind="variable"),
        make_element(3),
        scores={1: {"a": 0.8}, 2: {"a": 0.6}, 3: {"a": 0.5}},
    )
    weights = {"variable": 0.5, "field": 0.5}
    assert rank_score(frag, 1, kind_multipliers=weights) == 0.4
    assert set(top(frag, 3, kind_multipliers=weights).nodes) == {1, 2, 3}
    assert set(top(frag, 1, kind_multipliers=weights).nodes) == {3}
    assert set(top(frag.induced([1, 2]), 1, kind_multipliers=weights).nodes) == {1}
    # Explicit by reads the raw channel, consistently for top and score reads.
    assert rank_score(frag, 1, by="a", kind_multipliers=weights) == 0.8
    assert set(top(frag, 1, by="a", kind_multipliers=weights).nodes) == {1}


def test_cohere_uses_dedup_scores_when_selecting_seeds():
    from dataclasses import replace

    from codesense.ql import IndexField
    from codesense.ql.operators import cohere, match
    from codesense.ql.store import Posting
    from tests.unit.ql.test_unit_eval import (
        make_context as indexed_context,
    )
    from tests.unit.ql.test_unit_eval import (
        make_element as indexed_element,
    )

    ctx = indexed_context(
        elements=[indexed_element(i, str(i)) for i in range(1, 5)],
        postings={
            "dup": [Posting(1, IndexField.NAME)],
            "left": [Posting(2, IndexField.NAME)],
            "right": [Posting(2, IndexField.NAME)],
            "weak": [Posting(i, IndexField.NAME) for i in (3, 4)],
        },
    )
    ctx = replace(ctx, edges=InMemoryEdgeStore((Edge(1, 3, "calls"), Edge(2, 4, "calls"))))
    base = (
        match("dup", ctx, name="a")
        | match("dup", ctx, name="b")
        | match(["left", "right"], ctx)
        | match("weak", ctx, weight=0.1)
    )
    dedup = cohere(base, ctx, seeds=1, boost=0.15)
    assert "coherence" not in dedup.evidence_for(3).scores
    assert dedup.evidence_for(4).scores["coherence"] > 0
    raw = cohere(base, replace(ctx, dedup_cross_unit_terms=False), seeds=1, boost=0.15)
    assert raw.evidence_for(3).scores["coherence"] > 0


def test_cohere_uses_context_default_boost_and_honors_explicit_override():
    from dataclasses import replace

    from codesense.ql.operators import cohere

    frag = make_frag(make_element(1), make_element(2), scores={1: {"q": 0.8}, 2: {"q": 0.4}})
    ctx = replace(
        make_context((Edge(1, 2, "calls"),)), symbols=InMemorySymbolStore(frag.nodes.values())
    )
    assert score_of(cohere(frag, ctx, seeds=1), 2) == pytest.approx(0.48)
    assert score_of(cohere(frag, replace(ctx, cohere_boost=0.3), seeds=1), 2) == pytest.approx(0.52)
    assert score_of(cohere(frag, ctx, seeds=1, boost=0.6), 2) == pytest.approx(0.64)


@pytest.mark.parametrize(
    "name,value",
    [("cohere_boost", v) for v in [-0.1, True, float("nan"), float("inf")]]
    + [("low_priority_kind_weight", v) for v in [-0.1, 1.5, True, float("nan")]]
    + [("dedup_cross_unit_terms", 1), ("dedup_within_unit_terms", 1)],
)
def test_eval_context_validates_stage_b_ranking_parameters(name, value):
    from dataclasses import replace

    with pytest.raises(ValueError, match=name):
        replace(make_context(), **{name: value})


@pytest.mark.parametrize("parameter", ["factor", "max_boost_ratio"])
def test_boost_rejects_boolean_coefficients(parameter):
    from codesense.ql.operators import boost

    with pytest.raises(ValueError, match=parameter):
        boost(Frag(), Frag(), **{parameter: True})


class TestOnly:
    @pytest.mark.parametrize(
        "pattern,expected",
        [
            ("qutebrowser/misc/elf.py", {1}),
            ("qutebrowser/misc/*.py", {1, 2}),
            ("*meraki*", {3}),
            ("openlibrary/catalog/marc/", {4}),
            ("catalog/marc/", {4}),
            ("elf.py", {1}),
            ("misc", {1, 2}),
            ("misc/elf.py", {1}),
            ("qutebrowser\\misc\\elf.py", {1}),
            ("catalog/marc", {4}),
            ("library", set()),
        ],
    )
    def test_only_file_supports_exact_glob_prefix_and_path_segment(self, pattern, expected):
        frag = make_frag(
            *[
                make_element(i, file=file)
                for i, file in enumerate(
                    (
                        "qutebrowser/misc/elf.py",
                        "qutebrowser/misc/self.py",
                        "x/meraki/foo.py",
                        "openlibrary/catalog/marc/reader.py",
                        "catalog/marcus/reader.py",
                    ),
                    1,
                )
            ]
        )
        result = only(frag, file=pattern)
        assert set(result.nodes) == expected
        assert not only(Frag(), file=pattern)

    def test_only_and_project_keep_exact_function_and_support_callable_type_aliases(self):
        from codesense.ql.operators import project

        kinds = (
            "function",
            "method",
            "constructor",
            "class",
            "interface",
            "record",
            "enum",
            "annotation_type",
            "field",
        )
        elements = [make_element(i, kind=kind) for i, kind in enumerate(kinds, 1)]
        frag = make_frag(*elements)
        assert set(only(frag, kind="function").nodes) == {1}
        assert set(only(frag, kind="callable").nodes) == {1, 2, 3}
        assert set(only(frag, kind="type").nodes) == {4, 5, 6, 7, 8}
        ctx = make_context()
        for kind in ("function", "class", "type", "callable"):
            projected = project(frag, ctx, include_self=True, kind=kind)
            assert projected.nodes == only(frag, kind=kind).nodes

    def test_filters_by_element_kind(self) -> None:
        frag = make_frag(make_element(1, kind="method"), make_element(2, kind="class"))
        assert set(only(frag, kind="method").nodes) == {1}

    def test_accepts_several_kinds(self) -> None:
        frag = make_frag(
            make_element(1, kind="method"),
            make_element(2, kind="class"),
            make_element(3, kind="variable"),
        )
        assert set(only(frag, kind=["method", "class"]).nodes) == {1, 2}

    def test_filters_by_file(self) -> None:
        frag = make_frag(make_element(1, file="A.java"), make_element(2, file="B.java"))
        assert set(only(frag, file="B.java").nodes) == {2}

    def test_filters_by_language(self) -> None:
        frag = make_frag(make_element(1, language="java"), make_element(2, language="python"))
        assert set(only(frag, language="python").nodes) == {2}

    def test_several_conditions_combine_with_and(self) -> None:
        frag = make_frag(
            make_element(1, kind="method", file="A.java"),
            make_element(2, kind="method", file="B.java"),
        )
        assert set(only(frag, kind="method", file="A.java").nodes) == {1}

    def test_None_disables_a_condition(self) -> None:
        frag = make_frag(make_element(1), make_element(2))
        assert len(only(frag, kind=None)) == 2

    def test_an_empty_sequence_filters_everything_unlike_None(self) -> None:
        frag = make_frag(make_element(1), make_element(2))
        assert not only(frag, kind=[])

    def test_the_where_escape_hatch(self) -> None:
        frag = make_frag(make_element(1, name="getUser"), make_element(2, name="setUser"))
        assert set(only(frag, where=lambda e: e.name.startswith("get")).nodes) == {1}

    def test_preserves_evidence(self) -> None:
        frag = make_frag(make_element(1), scores={1: {"io": 0.5}})
        assert only(frag, kind="method").evidence_for(1).scores["io"] == 0.5

    def test_drops_dangling_edges(self) -> None:
        frag = Frag(
            nodes={1: make_element(1), 2: make_element(2, kind="class")},
            edges={(1, 2, "calls"): Edge(1, 2, "calls")},
        )
        assert only(frag, kind="method").edges == {}


class TestTop:
    def _frag(self) -> Frag:
        return make_frag(
            make_element(1),
            make_element(2),
            make_element(3),
            scores={1: {"io": 0.9}, 2: {"io": 0.5}, 3: {"io": 0.7}},
        )

    def test_takes_the_top_n(self) -> None:
        assert set(top(self._frag(), 2, by="io").nodes) == {1, 3}

    def test_returns_everything_when_n_exceeds_the_total(self) -> None:
        assert len(top(self._frag(), 99, by="io")) == 3

    def test_n_of_0_returns_nothing(self) -> None:
        assert not top(self._frag(), 0, by="io")

    def test_a_negative_n_raises(self) -> None:
        with pytest.raises(ValueError, match="non-negative"):
            top(self._frag(), -1)

    def test_without_by_it_ranks_on_the_sum_across_units(self) -> None:
        frag = make_frag(
            make_element(1),
            make_element(2),
            scores={1: {"io": 0.4, "perf": 0.4}, 2: {"io": 0.6}},
        )
        assert set(top(frag, 1).nodes) == {1}

    def test_ranking_on_one_unit_differs_from_the_sum(self) -> None:
        frag = make_frag(
            make_element(1),
            make_element(2),
            scores={1: {"io": 0.4, "perf": 0.9}, 2: {"io": 0.6}},
        )
        assert set(top(frag, 1, by="io").nodes) == {2}
        assert set(top(frag, 1).nodes) == {1}

    def test_ties_break_on_ascending_symbol_id_so_results_reproduce(self) -> None:
        frag = make_frag(make_element(3), make_element(1), scores={3: {"io": 0.5}, 1: {"io": 0.5}})
        assert set(top(frag, 1, by="io").nodes) == {1}

    def test_a_node_without_evidence_scores_0(self) -> None:
        frag = make_frag(make_element(1), make_element(2), scores={1: {"io": 0.5}})
        assert set(top(frag, 1, by="io").nodes) == {1}
        assert score_of(frag, 2, "io") == 0.0


class TestDegree:
    def _ctx(self) -> EvalContext:
        return make_context(
            (Edge(1, 2, "calls"), Edge(3, 2, "calls"), Edge(2, 4, "calls"), Edge(1, 5, "contains"))
        )

    def _frag(self) -> Frag:
        return make_frag(*(make_element(i) for i in range(1, 6)))

    def test_a_max_in_degree_selects_entry_points(self) -> None:
        assert set(degree(self._frag(), self._ctx(), max_in=0).nodes) == {1, 3, 5}

    def test_a_min_in_degree_finds_widely_called_code(self) -> None:
        assert set(degree(self._frag(), self._ctx(), min_in=2).nodes) == {2}

    def test_out_degree_conditions(self) -> None:
        assert set(degree(self._frag(), self._ctx(), min_out=1).nodes) == {1, 2, 3}

    def test_counted_per_edge_kind(self) -> None:
        """A `contains` edge must not count towards call degree."""
        assert 5 in degree(self._frag(), self._ctx(), edge="calls", max_in=0).nodes
        assert 5 not in degree(self._frag(), self._ctx(), edge="contains", max_in=0).nodes

    def test_edge_of_None_places_no_kind_restriction(self) -> None:
        assert 5 not in degree(self._frag(), self._ctx(), edge=None, max_in=0).nodes

    def test_degree_is_over_the_whole_graph_not_within_the_fragment(self) -> None:
        """ "This function is called from many places" is about its standing
        in the codebase."""
        partial = make_frag(make_element(2))
        assert set(degree(partial, self._ctx(), min_in=2).nodes) == {2}

    def test_returns_everything_unchanged_when_given_no_condition(self) -> None:
        assert len(degree(self._frag(), self._ctx())) == 5

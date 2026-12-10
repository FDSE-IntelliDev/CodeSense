"""Unit tests for registry / combine / satisfiers / `eval_unit`."""

from __future__ import annotations

import json
from dataclasses import asdict, replace

import pytest

from codesense.ql import Element, Evidence, IndexField, UnitHit, Verdict
from codesense.ql.combine import COMBINERS, combine
from codesense.ql.context import EvalContext
from codesense.ql.operators import eval_unit
from codesense.ql.registry import Registry
from codesense.ql.satisfiers import AnnotationSatisfier, LexicalSatisfier, ModifierSatisfier
from codesense.ql.store import (
    Expansion,
    InMemoryEdgeStore,
    InMemoryExpansionTable,
    InMemoryPostingIndex,
    InMemorySymbolStore,
    Posting,
)
from codesense.ql.term_resolution import TermResolver
from codesense.ql.unit import QueryUnit, Term

TOTAL = 1718


def _lexical_hits(frag):
    return [h for h in frag.evidence_for(1).unit_hits if h.signal == "lexical"]


def test_within_unit_dedup_collapses_exact_and_expansion_on_same_field_but_keeps_cross_field():
    from codesense.ql.operators import match, score_of

    ctx = make_context(
        postings={"repr": [Posting(1, IndexField.NAME), Posting(1, IndexField.SIGNATURE)]},
        expansion={"representation": [Expansion("repr", 0.8, "prefix")]},
    )
    terms = {"repr": 0.8, "representation": 0.8}
    result = match(terms, ctx)
    assert len(_lexical_hits(result)) == 2
    assert {h.field for h in _lexical_hits(result)} == {"name", "signature"}
    assert score_of(result, 1) == score_of(match({"repr": 0.8}, ctx), 1)
    old = match(terms, replace(ctx, dedup_within_unit_terms=False))
    assert len(_lexical_hits(old)) == 4
    assert score_of(old, 1) > score_of(result, 1)


def test_within_unit_dedup_collapses_case_variants_on_same_field():
    from codesense.ql.operators import match, score_of

    ctx = make_context(postings={"marc": [Posting(1, IndexField.NAME)]})
    result = match({"MARC": 1.0, "marc": 1.0}, ctx)
    assert len(_lexical_hits(result)) == 1
    assert score_of(result, 1) == pytest.approx(0.5)


@pytest.mark.parametrize("exact_weight,expected", [(1.0, 0.58125), (0.6, 0.41375), (0.1, 0.325)])
def test_within_unit_dedup_handles_compound_subtoken_partial_overlap_across_weight_regimes(
    exact_weight, expected
):
    from codesense.ql.operators import match, score_of

    ctx = make_context(postings={t: [Posting(1, IndexField.NAME)] for t in ("job", "backend")})
    result = match([("job", exact_weight), ("job_backend", 1.0)], ctx)
    assert score_of(result, 1) == pytest.approx(expected)
    hits = _lexical_hits(result)
    assert len(hits) == (1 if exact_weight == 0.1 else 2)
    assert all(sum(w for _, w in h.term_weights) == pytest.approx(h.score) for h in hits)
    if exact_weight > 0.1:
        assert hits[1].term_weights == (("backend", 0.1625),)
        assert "job←job_backend" not in hits[1].detail
        assert "backend←job_backend" in hits[1].detail


def test_within_unit_dedup_compounds_share_each_landed_token_once():
    from codesense.ql.operators import match

    ctx = make_context(
        postings={t: [Posting(1, IndexField.NAME)] for t in ("job", "backend", "worker")}
    )
    result = match(["job_backend", "job_worker"], ctx)
    hits = _lexical_hits(result)
    assert sorted(t for h in hits for t, _ in h.term_weights) == ["backend", "job", "worker"]
    assert all(sum(w for _, w in h.term_weights) == pytest.approx(h.score) for h in hits)
    reversed_result = match(["job_worker", "job_backend"], ctx)
    assert sorted((h.detail, h.score) for h in hits) == sorted(
        (h.detail, h.score) for h in _lexical_hits(reversed_result)
    )


def test_within_unit_dedup_preserves_distinct_landed_terms():
    from codesense.ql.operators import match, score_of

    ctx = make_context(
        postings={t: [Posting(1, IndexField.NAME)] for t in ("repr", "representation")}
    )
    result = match(["repr", "representation"], ctx)
    assert len(_lexical_hits(result)) == 2
    assert score_of(result, 1) == pytest.approx(0.75)


def test_within_unit_dedup_preserves_original_interleaved_field_order_and_score():
    from codesense.ql.operators import match, score_of

    ctx = make_context(
        postings={
            "one": [Posting(1, IndexField.NAME)],
            "two": [Posting(1, IndexField.SIGNATURE)],
            "three": [Posting(1, IndexField.NAME)],
        }
    )
    terms = [("one", 0.1), ("two", 0.1), ("three", 0.2)]
    old = match(terms, replace(ctx, dedup_within_unit_terms=False))
    new = match(terms, ctx)
    assert [h.field for h in _lexical_hits(new)] == ["name", "signature", "name"]
    assert _lexical_hits(new) == _lexical_hits(old)
    assert score_of(new, 1) == score_of(old, 1)


def test_within_unit_dedup_preserves_independent_satisfier_combine_semantics():
    unit = QueryUnit(
        "q",
        satisfiers=(
            LexicalSatisfier(terms=(Term("repr", weight=0.8),)),
            LexicalSatisfier(terms=(Term("repr", weight=0.4),)),
        ),
        combine="max",
    )
    ctx = make_context(postings={"repr": [Posting(1, IndexField.NAME)]})
    result = eval_unit(unit, ctx)
    assert result.evidence_for(1).scores["q"] == pytest.approx(0.4)


@pytest.mark.parametrize(
    "terms", ["cache", Term("cache"), ["cache"], (Term("cache"),), {"cache": 1.0}, [("cache", 1.0)]]
)
def test_match_normalizes_str_list_tuple_and_dict_terms(terms):
    from codesense.ql.operators import match

    ctx = make_context(postings={"cache": [Posting(1, IndexField.NAME)]})
    frag = match(terms, ctx, kind="method", file="A.java")
    assert set(frag.nodes) == {1} and frag.evidence_for(1).scores
    assert not match(terms, ctx, language="python")
    with pytest.raises((ValueError, TypeError)):
        match([], ctx)
    with pytest.raises(TypeError):
        match([1], ctx)


def test_match_auto_names_do_not_collide_for_different_term_sets():
    from codesense.ql.operators import match

    ctx = make_context(postings={"cache": [Posting(1, IndexField.NAME)]})
    frag = match(["cache", "warm"], ctx) | match(["cache", "cold"], ctx)
    assert len(frag.evidence_for(1).scores) == 2


def test_constructors_accept_singleton_and_list_inputs():
    lexical = LexicalSatisfier(terms=Term("cache"))
    assert lexical.terms == (Term("cache"),)
    assert QueryUnit("q", satisfiers=lexical).satisfiers == (lexical,)
    assert QueryUnit("q", satisfiers=[lexical]).satisfiers == (lexical,)
    assert AnnotationSatisfier(units=Term("cache"), names="Cache").names == ("Cache",)
    assert ModifierSatisfier(modifiers="static").modifiers == ("static",)
    with pytest.raises(TypeError):
        LexicalSatisfier(terms=["cache"])


def test_subtoken_combined_score_is_capped_below_exact():
    from codesense.ql.operators import match, score_of

    term = "RedGreenBlueYellow"
    ctx = make_context(
        elements=[make_element(1, term), make_element(2, "parts")],
        postings={
            term.casefold(): [Posting(1, IndexField.NAME)],
            **{part: [Posting(2, IndexField.NAME)] for part in ("red", "green", "blue", "yellow")},
        },
        subtoken_cap=0.65,
    )
    result = match(term, ctx)
    assert 0 < score_of(result, 2) <= 0.5 * 0.65
    assert score_of(result, 2) < score_of(result, 1)
    assert (
        sum(h.score for h in result.evidence_for(2).unit_hits if h.signal != Evidence.COMBINED)
        <= 0.5 * 0.65
    )
    generic = make_context(
        postings={"red": [Posting(1, IndexField.NAME)], "green": [Posting(1, IndexField.NAME)]},
        icf_floor=1.01,
    )
    assert not match("RedGreen", generic)


@pytest.mark.parametrize("dfs", [(1, 1, 1), (45, 45, 45), (45, 90, 5)])
@pytest.mark.parametrize("field", [IndexField.NAME, IndexField.CONTAINER])
def test_subtoken_cap_respects_the_strongest_child_icf(dfs, field):
    """Several common pieces must not outrank equally informative exact evidence."""
    from codesense.ql.operators import match, score_of

    postings = {
        "redgreenblue": [Posting(sid, field) for sid in [1, *range(3, min(dfs) + 2)]],
        **{
            word: [Posting(sid, field) for sid in [2, *range(100, 99 + df)]]
            for word, df in zip(("red", "green", "blue"), dfs, strict=True)
        },
    }
    ctx = make_context(
        elements=[make_element(1, "RedGreenBlue"), make_element(2, "parts")], postings=postings
    )
    frag = match("RedGreenBlue", ctx)
    assert score_of(frag, 2) == pytest.approx(score_of(frag, 1) * 0.65)
    assert score_of(frag, 2) > 0
    assert score_of(frag, 2) < score_of(frag, 1)


def make_element(symbol_id: int, name: str) -> Element:
    return Element(symbol_id=symbol_id, name=name, kind="method", file="A.java", span=(1, 2))


def make_context(
    *,
    postings: dict[str, list[Posting]] | None = None,
    expansion: dict[str, list[Expansion]] | None = None,
    elements: list[Element] | None = None,
    **kwargs: object,
) -> EvalContext:
    return EvalContext(
        symbols=InMemorySymbolStore(elements or [make_element(1, "flushBuf")]),
        postings=InMemoryPostingIndex(postings or {}, total_symbols=TOTAL),
        expansion=InMemoryExpansionTable(expansion or {}),
        edges=InMemoryEdgeStore([]),
        **kwargs,  # type: ignore[arg-type]
    )


class TestRegistry:
    def test_a_duplicate_registration_raises_rather_than_silently_overwriting(self) -> None:
        reg: Registry[int] = Registry("test entry")
        reg.register("a", 1)
        with pytest.raises(ValueError, match="already has an implementation named"):
            reg.register("a", 2)

    def test_an_unknown_name_lists_what_is_registered(self) -> None:
        reg: Registry[int] = Registry("test entry")
        reg.register("alpha", 1)
        with pytest.raises(KeyError, match="alpha"):
            reg.get("beta")

    def test_the_decorator_form(self) -> None:
        reg: Registry[object] = Registry("test entry")

        @reg.decorator("thing")
        class Thing:
            pass

        assert reg.get("thing") is Thing


class TestCombine:
    def test_all_three_strategies_are_registered(self) -> None:
        assert {"max", "sum", "noisy_or"} <= set(COMBINERS)

    def test_max(self) -> None:
        assert combine("max", [0.2, 0.9, 0.5]) == 0.9

    def test_sum(self) -> None:
        assert combine("sum", [0.2, 0.3]) == pytest.approx(0.5)

    def test_noisy_or_accumulates_several_weak_signals(self) -> None:
        assert combine("noisy_or", [0.5, 0.5]) == pytest.approx(0.75)

    def test_noisy_or_is_bounded_above_by_1(self) -> None:
        assert combine("noisy_or", [0.9] * 20) <= 1.0

    def test_noisy_or_clamps_out_of_range_components(self) -> None:
        """A component outside [0,1] makes the result meaningless, so clamp
        rather than let it through."""
        assert combine("noisy_or", [1.5]) == pytest.approx(1.0)
        assert combine("noisy_or", [-3.0]) == pytest.approx(0.0)

    def test_empty_input(self) -> None:
        assert combine("max", []) == 0.0
        assert combine("noisy_or", []) == 0.0

    def test_an_unknown_strategy_raises_immediately(self) -> None:
        with pytest.raises(KeyError, match="mean"):
            combine("mean", [0.5])


class TestTermAndUnit:
    def test_an_empty_term_raises(self) -> None:
        with pytest.raises(ValueError, match="must not be empty"):
            Term("")

    def test_an_empty_unit_name_raises(self) -> None:
        with pytest.raises(ValueError, match="must not be empty"):
            QueryUnit("")

    def test_the_default_combine_strategy_is_noisy_or(self) -> None:
        assert QueryUnit("io").combine == "noisy_or"


class TestLexicalSatisfier:
    def test_an_exact_hit(self) -> None:
        ctx = make_context(postings={"buf": [Posting(1, IndexField.NAME)]})
        assert 1 in LexicalSatisfier(terms=(Term("buf"),)).hits("io", ctx)

    def test_matches_the_projects_spelling_through_the_expansion_table(self) -> None:
        ctx = make_context(
            postings={"buf": [Posting(1, IndexField.NAME)]},
            expansion={"buffer": [Expansion("buf", 0.91, "prefix")]},
        )
        hits = LexicalSatisfier(terms=(Term("buffer"),)).hits("perf", ctx)
        assert "buf←buffer(prefix)" in hits[1][0].detail

    def test_derived_term_keeps_grounding_evidence(self) -> None:
        ctx = make_context(
            postings={"buf": [Posting(1, IndexField.NAME)]},
            expansion={"buffer": [Expansion("buf", 0.91, "prefix")]},
        )

        hits = LexicalSatisfier(terms=(Term("buffer", source="derived"),)).hits("perf", ctx)

        assert hits[1][0].detail == "buf←buffer(prefix)"

    def test_an_explicitly_requested_generic_word_is_down_weighted_not_excluded(self) -> None:
        """The ICF floor governs expansions only.

        A word the caller picked explicitly must not be silently dropped -- on
        netty exactly that discarded `buf` (on 15.4% of symbols) when the
        query was about buffers.
        """
        ctx = make_context(
            postings={
                "get": [Posting(i, IndexField.NAME) for i in range(207)],
                "login": [Posting(500, IndexField.NAME)],
            },
            elements=[make_element(i, f"m{i}") for i in range(600)],
        )
        generic = LexicalSatisfier(terms=(Term("get"),)).hits("io", ctx)
        rare = LexicalSatisfier(terms=(Term("login"),)).hits("io", ctx)
        assert generic, "an explicitly requested word must not be dropped"
        assert generic[0][0].score < rare[500][0].score, "but ICF should down-weight it"

    def test_a_generic_word_from_an_expansion_is_still_blocked(self) -> None:
        """The floor exists to block expansion noise; that must survive."""
        ctx = make_context(
            postings={"get": [Posting(i, IndexField.NAME) for i in range(207)]},
            expansion={"fetch": [Expansion("get", 0.9, "prefix")]},
            elements=[make_element(i, f"m{i}") for i in range(300)],
        )
        assert LexicalSatisfier(terms=(Term("fetch"),)).hits("io", ctx) == {}

    def test_a_rare_word_is_not_blocked(self) -> None:
        ctx = make_context(
            postings={"login": [Posting(1, IndexField.NAME)]},
        )
        assert LexicalSatisfier(terms=(Term("login"),)).hits("auth", ctx) != {}

    def test_the_search_can_be_restricted_to_certain_fields(self) -> None:
        ctx = make_context(
            postings={"buf": [Posting(1, IndexField.NAME), Posting(2, IndexField.DOC)]},
            elements=[make_element(1, "a"), make_element(2, "b")],
        )
        hits = LexicalSatisfier(terms=(Term("buf"),), fields=(IndexField.NAME,)).hits("io", ctx)
        assert set(hits) == {1}

    def test_a_name_hit_scores_higher_than_a_doc_hit(self) -> None:
        ctx = make_context(
            postings={"buf": [Posting(1, IndexField.NAME), Posting(2, IndexField.DOC)]},
            elements=[make_element(1, "a"), make_element(2, "b")],
        )
        hits = LexicalSatisfier(terms=(Term("buf"),)).hits("io", ctx)
        assert hits[1][0].score > hits[2][0].score

    def test_scoring_multiplies_so_every_hop_discounts(self) -> None:
        ctx = make_context(
            postings={"buf": [Posting(1, IndexField.DOC)]},
            expansion={"buffer": [Expansion("buf", 0.5, "prefix")]},
        )
        info = ctx.postings.term_info("buf")
        assert info is not None
        hit = LexicalSatisfier(terms=(Term("buffer", weight=0.5),), weight=0.5).hits("io", ctx)[1][
            0
        ]
        expected = 0.5 * 0.5 * 0.5 * ctx.field_weights.weight(IndexField.DOC) * info.icf_ratio
        assert hit.score == pytest.approx(expected)

    def test_a_word_with_no_hits_produces_no_evidence(self) -> None:
        assert LexicalSatisfier(terms=(Term("nope"),)).hits("io", make_context()) == {}


class TestAnnotationSatisfier:
    def test_searches_only_the_annotation_fields(self) -> None:
        ctx = make_context(
            postings={"cache": [Posting(1, IndexField.NAME), Posting(2, IndexField.ANNOTATION)]},
            elements=[make_element(1, "a"), make_element(2, "b")],
        )
        assert set(AnnotationSatisfier(units=(Term("cache"),)).hits("perf", ctx)) == {2}

    def test_searches_annotation_arguments_too(self) -> None:
        """The permission string in `@PreAuthorize` and the description in
        `@Schema` both live in the arguments."""
        ctx = make_context(postings={"query": [Posting(1, IndexField.ANNOTATION_ARG)]})
        assert set(AnnotationSatisfier(units=(Term("query"),)).hits("q", ctx)) == {1}

    def test_meta_annotation_expansion_is_fact_not_estimate(self) -> None:
        ctx = make_context(
            postings={"@GetMapping": [Posting(1, IndexField.ANNOTATION)]},
            expansion={"@RequestMapping": [Expansion("@GetMapping", 1.0, "meta")]},
        )
        hits = AnnotationSatisfier(names=("@RequestMapping",)).hits("http", ctx)
        assert "meta" in hits[1][0].detail

    def test_framework_expansion_grounds_and_hits_only_the_adapter_language(self) -> None:
        ctx = make_context(
            postings={
                "@GetMapping": [
                    Posting(1, IndexField.ANNOTATION),
                    Posting(2, IndexField.ANNOTATION),
                ],
            },
            expansion={"@RequestMapping": [Expansion("@GetMapping", 1.0, "meta", "java")]},
            elements=[
                Element(1, "get", "method", "A.java", (1, 2), language="java"),
                Element(2, "get", "function", "a.py", (1, 2), language="python"),
            ],
        )
        resolver = TermResolver(ctx)
        assert resolver.surfaces("@RequestMapping") == (
            Expansion("@GetMapping", 1.0, "meta", "java"),
        )
        assert resolver.postings("@RequestMapping") == (Posting(1, IndexField.ANNOTATION),)
        assert resolver.symbol_ids("@RequestMapping") == frozenset({1})
        satisfier = AnnotationSatisfier(names=("@RequestMapping",))
        hits = satisfier.hits("http", ctx)

        assert set(hits) == {1}
        info = ctx.postings.term_info("@GetMapping")
        assert info is not None
        assert hits[1][0].score == pytest.approx(
            satisfier.weight * ctx.field_weights.weight(IndexField.ANNOTATION) * info.icf_ratio
        )

    def test_exact_and_scoped_path_do_not_double_count_same_posting(self) -> None:
        ctx = make_context(
            postings={"@GetMapping": [Posting(1, IndexField.ANNOTATION)]},
            expansion={"@GetMapping": [Expansion("@GetMapping", 1.0, "meta", "java")]},
            elements=[Element(1, "get", "method", "A.java", (1, 2), language="java")],
        )
        satisfier = AnnotationSatisfier(names=("@GetMapping",))
        hits = satisfier.hits("http", ctx)

        assert [hit.detail for hit in hits[1]] == ["@GetMapping"]

    def test_the_default_weight_exceeds_the_lexical_one(self) -> None:
        assert AnnotationSatisfier().weight > LexicalSatisfier(terms=()).weight


class TestModifierSatisfier:
    def test_searches_only_the_modifier_field(self) -> None:
        ctx = make_context(
            postings={"native": [Posting(1, IndexField.MODIFIER), Posting(2, IndexField.NAME)]},
            elements=[make_element(1, "a"), make_element(2, "nativeHelper")],
        )
        assert set(ModifierSatisfier(modifiers=("native",)).hits("perf", ctx)) == {1}

    def test_a_generic_modifier_is_down_weighted_not_excluded(self) -> None:
        """Nearly every symbol is `public`, so it barely discriminates -- but
        if it was asked for explicitly it should still come back."""
        ctx = make_context(
            postings={
                "public": [Posting(i, IndexField.MODIFIER) for i in range(1600)],
                "native": [Posting(1, IndexField.MODIFIER)],
            },
            elements=[make_element(i, f"m{i}") for i in range(1700)],
        )
        common = ModifierSatisfier(modifiers=("public",)).hits("u", ctx)
        rare = ModifierSatisfier(modifiers=("native",)).hits("u", ctx)
        assert common
        assert common[0][0].score < rare[1][0].score

    def test_a_rare_modifier_is_kept(self) -> None:
        ctx = make_context(postings={"volatile": [Posting(1, IndexField.MODIFIER)]})
        assert ModifierSatisfier(modifiers=("volatile",)).hits("u", ctx) != {}

    def test_the_weight_sits_between_lexical_and_annotation(self) -> None:
        """A modifier is a language-level fact and beats lexical matching,
        but an annotation carries more specific meaning."""
        assert (
            LexicalSatisfier(terms=()).weight
            < ModifierSatisfier().weight
            < AnnotationSatisfier().weight
        )


class TestEvalUnit:
    def _ctx(self) -> EvalContext:
        return make_context(
            postings={
                "buf": [Posting(1, IndexField.NAME)],
                "cache": [Posting(1, IndexField.ANNOTATION)],
            },
            expansion={"buffer": [Expansion("buf", 0.91, "prefix")]},
        )

    def test_the_resulting_fragment_has_no_edges(self) -> None:
        unit = QueryUnit("perf", satisfiers=(LexicalSatisfier(terms=(Term("buf"),)),))
        assert eval_unit(unit, self._ctx()).edges == {}

    def test_the_nodes_themselves_come_from_the_symbol_store(self) -> None:
        unit = QueryUnit("perf", satisfiers=(LexicalSatisfier(terms=(Term("buf"),)),))
        assert eval_unit(unit, self._ctx()).nodes[1].name == "flushBuf"

    def test_no_raw_evidence_is_removed_only_a_summary_appended(self) -> None:
        unit = QueryUnit(
            "perf",
            satisfiers=(
                LexicalSatisfier(terms=(Term("buf"),)),
                AnnotationSatisfier(units=(Term("cache"),)),
            ),
        )
        signals = [h.signal for h in eval_unit(unit, self._ctx()).evidence_for(1).unit_hits]
        assert signals.count("lexical") == 1
        assert signals.count("annotation") == 1
        assert signals.count(Evidence.COMBINED) == 1

    def test_the_summary_is_not_double_counted_in_the_total(self) -> None:
        """Regression: `scores` once added the summary into the sum too,
        doubling the score."""
        unit = QueryUnit("perf", satisfiers=(AnnotationSatisfier(units=(Term("cache"),)),))
        evidence = eval_unit(unit, self._ctx()).evidence_for(1)
        annotation_hit = next(h for h in evidence.unit_hits if h.signal == "annotation")
        assert evidence.scores["perf"] == pytest.approx(annotation_hit.score)

    def test_several_signals_combine_above_a_single_one(self) -> None:
        lexical_only = QueryUnit("perf", satisfiers=(LexicalSatisfier(terms=(Term("buf"),)),))
        both = QueryUnit(
            "perf",
            satisfiers=(
                LexicalSatisfier(terms=(Term("buf"),)),
                AnnotationSatisfier(units=(Term("cache"),)),
            ),
        )
        ctx = self._ctx()
        one = eval_unit(lexical_only, ctx).evidence_for(1).scores["perf"]
        two = eval_unit(both, ctx).evidence_for(1).scores["perf"]
        assert two > one

    def test_the_combine_strategy_is_selectable(self) -> None:
        satisfiers = (
            LexicalSatisfier(terms=(Term("buf"),)),
            AnnotationSatisfier(units=(Term("cache"),)),
        )
        ctx = self._ctx()
        by_max = eval_unit(QueryUnit("p", satisfiers=satisfiers, combine="max"), ctx)
        by_or = eval_unit(QueryUnit("p", satisfiers=satisfiers, combine="noisy_or"), ctx)
        assert by_or.evidence_for(1).scores["p"] > by_max.evidence_for(1).scores["p"]

    def test_no_hits_returns_an_empty_fragment(self) -> None:
        unit = QueryUnit("perf", satisfiers=(LexicalSatisfier(terms=(Term("nope"),)),))
        assert not eval_unit(unit, self._ctx())

    def test_an_id_absent_from_the_symbol_store_stays_out(self) -> None:
        ctx = make_context(
            postings={"buf": [Posting(999, IndexField.NAME)]},
            elements=[make_element(1, "flushBuf")],
        )
        unit = QueryUnit("perf", satisfiers=(LexicalSatisfier(terms=(Term("buf"),)),))
        assert not eval_unit(unit, ctx)

    def test_a_satisfier_of_the_wrong_type_raises(self) -> None:
        with pytest.raises(TypeError, match="satisfiers must contain Satisfier"):
            QueryUnit("perf", satisfiers=("not a satisfier",))

    def test_the_resulting_fragment_takes_part_in_the_algebra(self) -> None:
        """Evaluating a unit gives a Frag directly, with no conversion."""
        left = eval_unit(
            QueryUnit("a", satisfiers=(LexicalSatisfier(terms=(Term("buf"),)),)), self._ctx()
        )
        right = eval_unit(
            QueryUnit("b", satisfiers=(AnnotationSatisfier(units=(Term("cache"),)),)), self._ctx()
        )
        merged = left & right
        units = {h.unit for h in merged.evidence_for(1).unit_hits}
        assert {"a", "b"} <= units


class TestEvidenceSerialisable:
    """Evidence is serialized for inspection and must survive JSON round trips."""

    def test_term_weights_round_trip_as_hashable_nested_tuples(self):
        original = UnitHit("q", "lexical", "job", term_weights=(("job", 0.25), ("backend", 0.1)))
        decoded = UnitHit(**json.loads(json.dumps(asdict(original))))
        assert decoded == original and hash(decoded) == hash(original)

    def test_evidence_round_trips_through_json(self) -> None:
        hit = UnitHit(unit="io", signal="lexical", detail="buf", field="name", score=0.5)
        restored = UnitHit(**json.loads(json.dumps(asdict(hit))))
        assert restored == hit

    def test_evidence_with_locations_round_trips_too(self) -> None:
        hit = UnitHit(unit="io", signal="lexical", detail="buf", span=(3, 9))
        payload = json.loads(json.dumps(asdict(hit)))
        assert UnitHit(**{**payload, "span": tuple(payload["span"])}) == hit

    def test_a_whole_evidence_record_serialises(self) -> None:
        ev = Evidence(
            unit_hits=(UnitHit("io", "lexical", "buf"),),
            verdicts=(Verdict("llm", "yes", "it is the login entry point"),),
        )
        assert (
            json.loads(json.dumps(asdict(ev)))["verdicts"][0]["reason"]
            == "it is the login entry point"
        )

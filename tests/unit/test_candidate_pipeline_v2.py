"""G1 contract and unit tests for V2 candidate pipeline, budget decoupling, and provenance."""

from __future__ import annotations

import importlib
from dataclasses import replace
from pathlib import Path

import pytest

from codesense.llm.config import LlmConfig
from codesense.llm.rerank import RerankCandidate, RerankOutcome, RerankSelection
from codesense.ql.context import EvalContext
from codesense.ql.expansion import ExpansionConfig, expand_candidates
from codesense.ql.fields import IndexField
from codesense.ql.frag import Edge, Element, Evidence, Frag, UnitHit, Verdict
from codesense.ql.operators import match, project
from codesense.ql.store.base import Posting
from codesense.ql.store.memory import (
    InMemoryEdgeStore,
    InMemoryExpansionTable,
    InMemoryPostingIndex,
    InMemorySymbolStore,
)
from codesense.search import (
    finalize_deterministic_candidates,
    resolve_candidate_budgets,
    search,
)
from evaluation.script_replay import (
    ReplayTarget,
    _run_saved_script,
    finalize_replay,
    infer_replay_mode,
)


class _ExplodingLlm:
    model = "exploding"

    def __getattr__(self, name: str):
        raise AssertionError(f"LLM should not be touched before validation: {name}")


class _SelectiveJudge:
    """Rejects a fixed set of symbol IDs while keeping every other judged item."""

    def __init__(self, reject_ids: set[int]) -> None:
        self.reject_ids = reject_ids
        self.submitted: list[int] = []

    def judge(self, concept: str, items):
        verdicts = {}
        for item in items:
            self.submitted.append(item.symbol_id)
            if item.symbol_id in self.reject_ids:
                verdicts[item.symbol_id] = Verdict(
                    source="test-judge", label="no", reason="rejected by policy", score=0.0
                )
            else:
                verdicts[item.symbol_id] = Verdict(
                    source="test-judge", label="yes", reason="accepted", score=1.0
                )
        return verdicts


def _build_large_context(count: int = 80) -> EvalContext:
    """Build ``count`` functions across multiple files with deterministic lexical hits."""
    elements = [
        Element(
            symbol_id=i,
            name=f"worker_{i}",
            kind="function",
            file=f"pkg/mod_{(i - 1) // 5}.py",
            span=(1, 10),
            signature=f"def worker_{i}():",
            doc=f"Worker {i} documentation",
        )
        for i in range(1, count + 1)
    ]
    # Add an owner class + 3 methods in file 0 so Stage 1 expansion triggers.
    elements.append(
        Element(
            symbol_id=1000,
            name="CoreManager",
            kind="class",
            file="pkg/mod_0.py",
            span=(1, 50),
            signature="class CoreManager:",
        )
    )
    elements.append(
        Element(
            symbol_id=1001,
            name="helper_neighbor",
            kind="method",
            file="pkg/mod_0.py",
            span=(52, 60),
            container="CoreManager",
        )
    )
    elements.append(
        Element(
            symbol_id=1002,
            name="helper_sibling",
            kind="method",
            file="pkg/mod_0.py",
            span=(62, 70),
            container="CoreManager",
        )
    )
    edges = [
        Edge(1000, 1, "contains"),
        Edge(1000, 2, "contains"),
        Edge(1000, 3, "contains"),
        Edge(1000, 1001, "contains"),
        Edge(1000, 1002, "contains"),
        Edge(1, 1001, "calls"),  # 1001 is BOTH neighbor & sibling; 1002 is sibling only.
    ]
    postings: dict[str, list[Posting]] = {
        "worker": [Posting(i, IndexField.NAME, 1) for i in range(1, count + 1)],
    }
    for i in range(1, count + 1):
        postings[f"worker_{i}"] = [Posting(i, IndexField.NAME, 1)]
    return EvalContext(
        symbols=InMemorySymbolStore(elements),
        postings=InMemoryPostingIndex(postings, total_symbols=count + 20),
        expansion=InMemoryExpansionTable({}),
        edges=InMemoryEdgeStore(edges),
    )


# ---------------------------------------------------------------------------
# 1. Budget resolution & pre-LLM validation
# ---------------------------------------------------------------------------


def test_budget_resolution_defaults_and_legacy_mapping() -> None:
    # Default independent values: K=20 -> W=35, B=35.
    b = resolve_candidate_budgets(20)
    assert (b.limit, b.expansion_margin, b.expansion_window, b.rerank_pool_limit) == (
        20,
        15,
        35,
        35,
    )
    # Changing expansion_margin NEVER derives rerank_pool_limit.
    b_indep = resolve_candidate_budgets(20, expansion_margin=30)
    assert (b_indep.expansion_window, b_indep.rerank_pool_limit) == (50, 35)
    # Changing rerank_pool_limit NEVER changes expansion_margin.
    b_pool = resolve_candidate_budgets(20, rerank_pool_limit=60)
    assert (b_pool.expansion_window, b_pool.rerank_pool_limit) == (35, 60)
    # Standalone legacy pool_margin maps both.
    b_legacy = resolve_candidate_budgets(20, pool_margin=25)
    assert (b_legacy.expansion_margin, b_legacy.expansion_window, b_legacy.rerank_pool_limit) == (
        25,
        45,
        45,
    )
    # K=0 yields effective W=0, B=0.
    b_zero = resolve_candidate_budgets(0, expansion_margin=10, rerank_pool_limit=50)
    assert (b_zero.limit, b_zero.expansion_window, b_zero.rerank_pool_limit) == (0, 0, 0)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"pool_margin": 10, "expansion_margin": 15},
        {"pool_margin": 10, "rerank_pool_limit": 35},
        {"pool_margin": 10, "expansion_margin": 10, "rerank_pool_limit": 30},
        {"rerank_pool_limit": 10},  # B < K (20)
        {"expansion_margin": -1},
        {"expansion_margin": True},
        {"rerank_pool_limit": -5},
        {"rerank_pool_limit": False},
        {"pool_margin": "15"},
    ],
)
def test_budget_resolution_rejects_invalid_and_mixed_inputs_before_llm(kwargs) -> None:
    ctx = _build_large_context(25)
    with pytest.raises(ValueError):
        search("worker", ctx, route="codegen", llm=_ExplodingLlm(), limit=20, trace=False, **kwargs)


def test_online_search_rejects_unknown_pipeline_version_or_strategy_before_llm() -> None:
    ctx = _build_large_context(25)
    with pytest.raises(ValueError, match="candidate_pipeline_version"):
        search(
            "worker",
            ctx,
            route="codegen",
            llm=_ExplodingLlm(),
            candidate_pipeline_version="v9",
            trace=False,
        )
    with pytest.raises(ValueError, match="pool_strategy"):
        search(
            "worker",
            ctx,
            route="codegen",
            llm=_ExplodingLlm(),
            pool_strategy="A4",
            trace=False,
        )


# ---------------------------------------------------------------------------
# 2. S5 bit-for-bit invariance across rerank, B, and pool_strategy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("enable_expansion", [False, True])
def test_s5_invariance_across_rerank_budgets_and_pool_strategies(
    monkeypatch, enable_expansion: bool
) -> None:
    ctx = _build_large_context(80)
    # Give distinct scores so ordering is completely deterministic and spans 80 nodes.
    frag = Frag(
        nodes={i: ctx.symbols.get(i) for i in range(1, 81)},
        evidence={
            i: Evidence((UnitHit("q", "lexical", "worker", field="name", score=100.0 - i),))
            for i in range(1, 81)
        },
    )
    baseline = finalize_deterministic_candidates(
        frag,
        ctx=ctx,
        query="worker",
        route="codegen",
        target=(),
        limit=20,
        expansion_margin=15,
        rerank_pool_limit=35,
        enable_candidate_expansion=enable_expansion,
        build_pool=False,
        pipeline_version="v2",
    )
    assert baseline.rerank_pool_ids == ()

    def reverse_suffix_selector(*, prefix_ids, suffix_ids, suffix_scores, view, pool_limit):
        chosen = list(reversed(sorted(suffix_ids, key=lambda sid: (-suffix_scores[sid], sid))))[
            : pool_limit - len(prefix_ids)
        ]
        return [*prefix_ids, *chosen], {"strategy": "test_reverse"}

    for pool_limit in (20, 35, 50, 80):
        for selector in (None, reverse_suffix_selector):
            bundle = finalize_deterministic_candidates(
                frag,
                ctx=ctx,
                query="worker",
                route="codegen",
                target=(),
                limit=20,
                expansion_margin=15,
                rerank_pool_limit=pool_limit,
                enable_candidate_expansion=enable_expansion,
                build_pool=True,
                materialize_rerank_pool=True,
                pipeline_version="v2",
                pool_selector=selector,
            )
            # S5 invariance: items, order, scores, sources, why identical bit-for-bit.
            assert bundle.final_hits == baseline.final_hits
            assert bundle.static_hits == baseline.static_hits
            # S6 contract: locks S5 prefix, unique IDs, len <= B.
            s5_ids = tuple(h.symbol_id for h in baseline.final_hits)
            assert bundle.rerank_pool_ids[: len(s5_ids)] == s5_ids
            assert len(set(bundle.rerank_pool_ids)) == len(bundle.rerank_pool_ids)
            assert len(bundle.rerank_pool_ids) <= pool_limit
            if pool_limit == 20:
                assert bundle.rerank_pool_ids == s5_ids


# ---------------------------------------------------------------------------
# 3. Out-of-window S-S3 rerank preservation & no snippet reading when rerank=False
# ---------------------------------------------------------------------------


def test_rerank_preserves_out_of_window_s_candidate_and_skips_snippets_when_disabled(
    monkeypatch, tmp_path: Path
) -> None:
    ctx = _build_large_context(70)
    monkeypatch.setattr(
        "codesense.llm.ScriptGenerator.generate",
        lambda *a, **k: 'answer = match(["worker"])',
    )

    # First: rerank=False must NOT instantiate SnippetReader or build S6.
    def forbid_snippet_reader(*args, **kwargs):
        raise AssertionError("SnippetReader must not run when rerank=False")

    monkeypatch.setattr("codesense.source.snippets.SnippetReader", forbid_snippet_reader)
    static_res = search(
        "worker",
        ctx,
        route="codegen",
        llm=LlmConfig(api_key="test"),
        limit=10,
        expansion_margin=5,  # W = 15
        rerank_pool_limit=60,  # B = 60 -> reaches deep into S - S3
        rerank=False,
        source_root=tmp_path,
        trace=False,
    )
    assert len(static_res.hits) == 10
    assert static_res.rerank is None
    assert static_res.pipeline is not None
    assert static_res.pipeline["candidate_pipeline_version"] == "v2"
    assert static_res.pipeline["expansion_window"] == 15
    assert static_res.pipeline["rerank_pool_limit"] == 60

    # Now restore SnippetReader and test rerank selecting symbol #50 (strictly outside W=15!).
    monkeypatch.undo()
    monkeypatch.setattr(
        "codesense.llm.ScriptGenerator.generate",
        lambda *a, **k: 'answer = match(["worker"])',
    )
    seen_candidates: list[RerankCandidate] = []

    def fake_rerank(self, query, candidates, *, limit):
        seen_candidates.extend(candidates)
        by_sid = {c.symbol_id: c for c in candidates}
        # Symbol 50 is strictly outside expansion window W=15, yet inside B=60!
        assert 50 in by_sid
        assert by_sid[50].source == "base"
        assert "worker@name" in by_sid[50].evidence
        return RerankOutcome(
            selections=(
                RerankSelection(50, "high", "promoted from S tail outside S3"),
                RerankSelection(1, "medium", "top static"),
            ),
            status="completed",
        )

    monkeypatch.setattr("codesense.llm.rerank.SnippetReranker.rerank", fake_rerank)
    reranked = search(
        "worker",
        ctx,
        route="codegen",
        llm=LlmConfig(api_key="test"),
        limit=10,
        expansion_margin=5,  # W = 15
        rerank_pool_limit=60,  # B = 60
        rerank=True,
        rerank_min_keep=0,
        source_root=tmp_path,
        trace=False,
    )
    assert len(seen_candidates) == 60
    assert reranked.pre_rerank_hits == tuple(static_res.hits)
    assert [h.symbol_id for h in reranked.hits] == [50, 1]
    promoted = reranked.hits[0]
    assert promoted.name == "worker_50"
    assert promoted.score > 0
    assert "promoted from S tail outside S3" in promoted.why
    assert "worker@name" in promoted.why


# ---------------------------------------------------------------------------
# 4. Counterfactual truncation-order case (transformers-22496 shape)
# ---------------------------------------------------------------------------


def test_v2_preserves_targets_when_top35_has_only_11_valid_targets(monkeypatch) -> None:
    """First 35 raw hits contain 24 file nodes + 11 functions; 30 more functions follow."""
    elements = [
        Element(i, f"f_{i}.py", "file", f"pkg/f_{i}.py", (1, 100)) for i in range(1, 25)
    ] + [Element(100 + i, f"fn_{i}", "function", f"pkg/m_{i}.py", (1, 10)) for i in range(1, 42)]
    ctx = EvalContext(
        symbols=InMemorySymbolStore(elements),
        postings=InMemoryPostingIndex({}, total_symbols=len(elements)),
        expansion=InMemoryExpansionTable({}),
        edges=InMemoryEdgeStore(()),
    )
    nodes = {el.symbol_id: el for el in elements}
    evidence = {
        **{i: Evidence((UnitHit("q", "lexical", "x", score=100.0 - i),)) for i in range(1, 25)},
        **{
            100 + i: Evidence((UnitHit("q", "lexical", "x", score=50.0 - i),)) for i in range(1, 42)
        },
    }
    raw_frag = Frag(nodes=nodes, evidence=evidence)
    search_mod = importlib.import_module("codesense.search")
    monkeypatch.setattr(search_mod, "_codegen", lambda *a, **k: (raw_frag, "script", [], ()))
    res_v2 = search(
        "find functions",
        ctx,
        route="codegen",
        llm=LlmConfig(api_key="test"),
        limit=20,
        expansion_margin=15,
        rerank_pool_limit=40,
        candidate_pipeline_version="v2",
        trace=False,
    )
    # V2 filters file nodes BEFORE truncating -> full 20 valid functions!
    assert len(res_v2.hits) == 20
    assert all(h.kind == "function" for h in res_v2.hits)

    # V1 replay truncates raw_frag to 35 first -> only 11 functions survive before backfill.
    replay_v1 = finalize_replay(
        raw_frag,
        ctx,
        query="find functions",
        route="codegen",
        understanding=None,
        limit=20,
        answer_gold=(),
        pool_margin=15,
        replay_mode="v1_faithful",
        return_bundle=True,
    )
    assert len(replay_v1["deterministic_bundle"].static_hits) == 11


# ---------------------------------------------------------------------------
# 5. Dual-source S ∩ S3 max score (no double counting) & mixed targets
# ---------------------------------------------------------------------------


def test_dual_source_takes_max_score_and_records_both_sources() -> None:
    ctx = _build_large_context(30)
    # Include CoreManager (1000) in S with a low score (0.1), outside top-K=5,
    # while its 3 methods (1, 2, 3) have high scores so Roll-up ALSO adds 1000 with higher score!
    nodes = {i: ctx.symbols.get(i) for i in range(1, 21)}
    nodes[1000] = ctx.symbols.get(1000)
    evidence = {
        i: Evidence((UnitHit("q", "lexical", "worker", field="name", score=1.0 - 0.02 * i),))
        for i in range(1, 21)
    }
    evidence[1000] = Evidence((UnitHit("q", "lexical", "core", field="doc", score=0.10),))
    frag = Frag(nodes=nodes, evidence=evidence)

    bundle = finalize_deterministic_candidates(
        frag,
        ctx=ctx,
        query="worker",
        route="codegen",
        target=(),
        limit=5,
        expansion_margin=2,  # W = 7 -> 1000 (score 0.10) is outside base window!
        rerank_pool_limit=20,
        enable_candidate_expansion=True,
        build_pool=True,
        materialize_rerank_pool=True,
        pipeline_version="v2",
    )
    assert bundle.expanded is not None
    assert 1000 in bundle.expanded.rollup_added_ids
    assert 1000 in bundle.enforced_frag.nodes
    entry_1000 = next(e for e in bundle.rerank_pool_entries if e.symbol_id == 1000)
    assert "base" in entry_1000.sources and "rollup" in entry_1000.sources
    # Dual-source suffix score is max(0.10, addition_score), NOT 0.10 + addition_score.
    expected = max(0.10, bundle.expanded.addition_scores[1000])
    assert bundle.candidate_view.suffix_score(1000) == pytest.approx(expected)


def test_mixed_target_with_file_projection_and_empty_s() -> None:
    elements = [
        Element(1, "fn_a", "function", "a.py", (1, 5)),
        Element(2, "a.py", "file", "a.py", (1, 20)),
        Element(3, "ClsA", "class", "a.py", (6, 15)),
    ]
    ctx = EvalContext(
        symbols=InMemorySymbolStore(elements),
        postings=InMemoryPostingIndex({}, total_symbols=3),
        expansion=InMemoryExpansionTable({}),
        edges=InMemoryEdgeStore((Edge(1, 2, "in_file"), Edge(3, 2, "in_file"))),
    )
    # Empty S produces empty S5 and empty S6.
    empty_bundle = finalize_deterministic_candidates(
        Frag(),
        ctx=ctx,
        query="nothing",
        route="planned",
        target=(),
        limit=10,
        build_pool=True,
        materialize_rerank_pool=True,
        pipeline_version="v2",
    )
    assert empty_bundle.final_hits == () and empty_bundle.rerank_pool_ids == ()

    # Mixed target ("function", "file") projects file 2 and excludes class 3.
    raw = Frag(
        nodes={1: elements[0], 3: elements[2]},
        evidence={
            1: Evidence((UnitHit("q", "lexical", "a", score=0.9),)),
            3: Evidence((UnitHit("q", "lexical", "a", score=0.8),)),
        },
    )
    res = search(
        "find fn_a and its file",
        ctx,
        route="codegen",
        llm=None,  # degrades to lexical -> skips expansion/rerank cleanly
        target=("function", "file"),
        trace=False,
    )
    assert res.route == "lexical" and res.rerank is None

    from codesense.search import _enforce_target

    enforced = _enforce_target(raw, ctx, ("function", "file"))
    assert set(enforced.nodes) == {1, 2}
    bundle = finalize_deterministic_candidates(
        enforced,
        ctx=ctx,
        query="a",
        route="planned",
        target=("function", "file"),
        limit=5,
        build_pool=True,
        materialize_rerank_pool=True,
        pipeline_version="v2",
    )
    assert set(bundle.rerank_pool_ids) == {1, 2}


# ---------------------------------------------------------------------------
# 6. Public Intent rejection excludes IDs from expansion, backfill, and S6
# ---------------------------------------------------------------------------


def test_public_intent_rejected_ids_excluded_from_expansion_backfill_and_s6(monkeypatch) -> None:
    ctx = _build_large_context(30)
    # Reject symbol 1000 (CoreManager, would otherwise be added by Roll-up!),
    # symbol 1001 (neighbor, would otherwise be added by Cluster!),
    # and symbol 10 (would otherwise enter backfill or S6!).
    judge = _SelectiveJudge(reject_ids={10, 1000, 1001})
    judged_ctx = replace(ctx, judge=judge)

    # Script returns 25 candidates where tail has low ratio so public intent triggers.
    nodes = {i: ctx.symbols.get(i) for i in range(1, 26)}
    nodes[1000] = ctx.symbols.get(1000)
    nodes[1001] = ctx.symbols.get(1001)
    evidence = {
        **{
            i: Evidence(
                (UnitHit("q", "lexical", "worker", field="name", score=10.0 if i <= 3 else 0.5),)
            )
            for i in range(1, 26)
        },
        1000: Evidence((UnitHit("q", "lexical", "worker", field="doc", score=0.4),)),
        1001: Evidence((UnitHit("q", "lexical", "worker", field="doc", score=0.4),)),
    }
    raw_frag = Frag(nodes=nodes, evidence=evidence)
    search_mod = importlib.import_module("codesense.search")
    monkeypatch.setattr(search_mod, "_codegen", lambda *a, **k: (raw_frag, "script", [], ()))
    seen_s6: list[int] = []

    def fake_rerank(self, query, candidates, *, limit):
        seen_s6.extend(c.symbol_id for c in candidates)
        return RerankOutcome(
            selections=tuple(
                RerankSelection(c.symbol_id, "high", "ok") for c in candidates[:limit]
            ),
            status="completed",
        )

    monkeypatch.setattr("codesense.llm.rerank.SnippetReranker.rerank", fake_rerank)
    res = search(
        "worker",
        judged_ctx,
        route="codegen",
        llm=LlmConfig(api_key="test"),
        judge=True,
        limit=10,
        expansion_margin=15,
        rerank_pool_limit=30,
        rerank=True,
        trace=False,
    )
    assert res.pipeline is not None
    assert res.pipeline["public_intent"]["triggered"] is True
    assert res.pipeline["public_intent"]["rejected_count"] == 3
    for rejected in (10, 1000, 1001):
        assert rejected not in seen_s6
        assert all(h.symbol_id != rejected for h in res.hits)
        assert all(h.symbol_id != rejected for h in res.pre_rerank_hits)


# ---------------------------------------------------------------------------
# 7. Online V2 == Offline V2 faithful replay parity
# ---------------------------------------------------------------------------


def test_online_v2_matches_offline_v2_faithful_replay(monkeypatch) -> None:
    ctx = _build_large_context(60)
    script = 'answer = match(["worker"])'
    monkeypatch.setattr("codesense.llm.ScriptGenerator.generate", lambda *a, **k: script)
    online = search(
        "worker",
        ctx,
        route="codegen",
        llm=LlmConfig(api_key="test"),
        limit=15,
        expansion_margin=10,
        rerank_pool_limit=40,
        rerank=False,
        candidate_pipeline_version="v2",
        trace=False,
    )
    target = ReplayTarget(
        query_id="q1",
        repo="org/repo",
        base_commit="",
        query="worker",
        route="codegen",
        actual_route="codegen",
        route_fidelity=True,
        script=script,
        understanding=None,
        answer=(),
        trace_answers=(),
        candidate_answers=(),
        original_metrics={},
        notes=(),
        saved_target=online.target,
    )
    answer, err = _run_saved_script(target, ctx)
    assert err is None
    replay = finalize_replay(
        answer,
        ctx,
        query="worker",
        route="codegen",
        understanding=None,
        limit=15,
        answer_gold=(),
        expansion_margin=10,
        rerank_pool_limit=40,
        replay_mode="v2_faithful",
        saved_target=online.target,
        return_bundle=True,
    )
    assert infer_replay_mode({"candidate_pipeline_version": "v2"}) == "v2_faithful"
    assert infer_replay_mode({}) == "v1_faithful"
    assert [(h.symbol_id, h.score, h.why) for h in online.hits] == [
        (h.symbol_id, h.score, h.why) for h in replay["deterministic_bundle"].final_hits
    ]


# ---------------------------------------------------------------------------
# 8. Provenance (§5.1): UnitHit match_reason/origin/projected + Cluster split
# ---------------------------------------------------------------------------


def test_unit_hit_provenance_across_dedup_scale_and_project() -> None:
    elements = [
        Element(1, "DMatrix", "class", "a.py", (1, 10)),
        Element(2, "caller_a", "function", "b.py", (1, 10)),
        Element(3, "caller_b", "function", "c.py", (1, 10)),
    ]
    ctx = EvalContext(
        symbols=InMemorySymbolStore(elements),
        postings=InMemoryPostingIndex(
            {
                "dmatrix": [Posting(1, IndexField.NAME, 1), Posting(2, IndexField.BODY, 1)],
            },
            total_symbols=10,
        ),
        expansion=InMemoryExpansionTable({}),
        edges=InMemoryEdgeStore((Edge(2, 1, "references"), Edge(3, 2, "calls"))),
    )
    matched = match(["DMatrix"], ctx)
    hits_1 = [h for h in matched.evidence_for(1).unit_hits if h.signal == "lexical"]
    assert len(hits_1) == 1
    assert hits_1[0].origin_symbol_id == 1
    assert hits_1[0].match_reason == "exact"
    assert hits_1[0].query_term == "DMatrix"
    assert hits_1[0].projected is False

    # Backward damped projection marks carried lexical hits as projected=True
    # while keeping origin_symbol_id=1 and creating a direct graph witness.
    hop1 = project(matched.induced((1,)), ctx, edge="references", direction="backward")
    carried_lex = [h for h in hop1.evidence_for(2).unit_hits if h.signal == "lexical"]
    graph_1 = [h for h in hop1.evidence_for(2).unit_hits if h.signal == "graph"]
    assert carried_lex and carried_lex[0].projected is True and carried_lex[0].origin_symbol_id == 1
    assert graph_1 and graph_1[0].projected is False and graph_1[0].field == "references"

    # Second hop projection flips hop1's graph witness to projected=True!
    hop2 = project(hop1, ctx, edge="calls", direction="backward")
    graph_2_direct = [
        h for h in hop2.evidence_for(3).unit_hits if h.signal == "graph" and not h.projected
    ]
    graph_2_inherited = [
        h for h in hop2.evidence_for(3).unit_hits if h.signal == "graph" and h.projected
    ]
    assert len(graph_2_direct) == 1 and graph_2_direct[0].field == "calls"
    assert len(graph_2_inherited) == 1 and graph_2_inherited[0].field == "references"

    # Merge order invariance: direct match beats projected copy when core 7-tuple matches.
    direct_hit = UnitHit(
        "q",
        "lexical",
        "DMatrix",
        field="name",
        score=0.5,
        term_weights=(("dmatrix", 0.5),),
        match_reason="exact",
        origin_symbol_id=1,
        query_term="DMatrix",
        projected=False,
    )
    proj_hit = replace(direct_hit, origin_symbol_id=2, projected=True)
    m1 = Evidence((direct_hit,)).merge(Evidence((proj_hit,)))
    m2 = Evidence((proj_hit,)).merge(Evidence((direct_hit,)))
    assert len(m1.unit_hits) == 1 and m1.unit_hits[0].projected is False
    assert len(m2.unit_hits) == 1 and m2.unit_hits[0].projected is False


def test_expand_candidates_splits_cluster_neighbors_and_siblings() -> None:
    ctx = _build_large_context(10)
    frag = Frag(
        nodes={i: ctx.symbols.get(i) for i in range(1, 7)},
        evidence={
            i: Evidence((UnitHit("q", "lexical", "worker", field="name", score=1.0 - 0.05 * i),))
            for i in range(1, 7)
        },
    )
    expanded = expand_candidates(frag, ctx, limit=5, config=ExpansionConfig(pool_margin=2))
    assert 1001 in expanded.cluster_neighbor_ids
    assert 1001 in expanded.cluster_sibling_ids
    assert 1002 in expanded.cluster_sibling_ids
    assert 1002 not in expanded.cluster_neighbor_ids
    assert expanded.cluster_added_ids == (
        expanded.cluster_neighbor_ids | expanded.cluster_sibling_ids
    )


# ---------------------------------------------------------------------------
# 9. TrailingTopCapture single-pass proof
# ---------------------------------------------------------------------------


def test_trailing_top_capture_distinguishes_proven_as_returned_and_unrecoverable() -> None:
    ctx = _build_large_context(30)

    def run_src(script: str):
        target = ReplayTarget(
            "q", "o/r", "", "worker", "codegen", "codegen", True, script, None, (), (), (), {}, ()
        )
        return _run_saved_script(target, ctx, capture_trailing_top=True)

    # 1. Direct trailing top -> proven_trailing_top with full 30-node input captured.
    ans1, err1, cap1 = run_src('c = match(["worker"])\nanswer = top(c, 10)')
    assert err1 is None and len(ans1) == 10
    assert cap1.status == "proven_trailing_top"
    assert cap1.limit_arg == 10 and cap1.counterfactual_frag is not None
    assert len(cap1.counterfactual_frag) == 30

    # 2. No trailing top (even with intermediate seed top) -> as_returned.
    ans2, err2, cap2 = run_src('s = top(match(["worker"]), 5)\nc = match(["worker"])\nanswer = c')
    assert err2 is None and len(ans2) == 30
    assert cap2.status == "as_returned" and cap2.counterfactual_frag is ans2

    # 3. Post-processed top on answer assignment -> unrecoverable_trailing_top.
    ans3, err3, cap3 = run_src('c = match(["worker"])\nanswer = only(top(c, 10), kind="function")')
    assert err3 is None and len(ans3) == 10
    assert cap3.status == "unrecoverable_trailing_top" and cap3.counterfactual_frag is None

"""Tests for Stage 1 expansion (Roll-up + Main-File Cluster), Stage 2A
protected static selection, snippet slicing, and Stage 2B optional LLM rerank.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from codesense.llm.config import LlmConfig
from codesense.llm.rerank import RerankCandidate, SnippetReranker
from codesense.llm.usage import UsageTracker
from codesense.ql.context import EvalContext
from codesense.ql.expansion import (
    ExpansionConfig,
    expand_candidates,
    protected_static_select,
)
from codesense.ql.frag import Edge, Element, Evidence, Frag, UnitHit
from codesense.ql.store.memory import (
    InMemoryEdgeStore,
    InMemoryExpansionTable,
    InMemoryPostingIndex,
    InMemorySymbolStore,
)
from codesense.search import search
from codesense.source.snippets import SnippetReader


def rerank_context(monkeypatch, *, fallback=False):
    """Twelve matched functions over three files, two explicitly selected by LLM."""
    from codesense.llm.rerank import RerankOutcome, RerankSelection
    from codesense.ql.fields import IndexField
    from codesense.ql.store.base import Posting

    elements = [
        Element(i, f"handler_{i}", "function", f"pkg/{(i - 1) // 4}.py", (1, 2))
        for i in range(1, 13)
    ]
    ctx = EvalContext(
        symbols=InMemorySymbolStore(elements),
        postings=InMemoryPostingIndex(
            {"handler": [Posting(i, IndexField.NAME, 1) for i in range(1, 13)]}, total_symbols=100
        ),
        expansion=InMemoryExpansionTable({}),
        edges=InMemoryEdgeStore(()),
    )
    monkeypatch.setattr(
        "codesense.llm.ScriptGenerator.generate", lambda *a, **k: "answer = match('handler')"
    )
    outcome = (
        RerankOutcome((), "fallback", "invalid output")
        if fallback
        else RerankOutcome(
            (RerankSelection(1, "high", "core"), RerankSelection(5, "medium", "helper")),
            "completed",
        )
    )
    monkeypatch.setattr("codesense.llm.rerank.SnippetReranker.rerank", lambda *a, **k: outcome)
    return ctx


@pytest.mark.parametrize("minimum", [0, 5, 10, 20])
def test_search_rerank_min_keep_parameter_controls_top_up_and_separates_tier_counts(
    monkeypatch, minimum
):
    result = search(
        "handler",
        rerank_context(monkeypatch),
        llm=LlmConfig(api_key="test"),
        rerank=True,
        rerank_min_keep=minimum,
        limit=12,
        trace=False,
    )
    audit = result.rerank
    expected = max(2, min(minimum, 12))
    assert len(result.hits) == expected
    assert audit["min_keep"] == min(minimum, 12)
    assert audit["llm_selected_count"] == sum(audit["tier_counts"].values()) == 2
    assert audit["tier_counts"] == {"high": 1, "medium": 1, "low": 0}
    assert audit["topped_up_count"] == expected - 2
    assert audit["status"] == ("completed_topped_up" if expected > 2 else "completed")
    assert [h.symbol_id for h in result.hits[:2]] == [1, 5]
    assert all(("rerank:" in h.why) is (h.symbol_id in {1, 5}) for h in result.hits)


def test_search_rerank_records_file_retention_and_dropped_files(monkeypatch):
    result = search(
        "handler",
        rerank_context(monkeypatch),
        llm=LlmConfig(api_key="test"),
        rerank=True,
        rerank_min_keep=0,
        limit=12,
        trace=False,
    )
    assert result.rerank["input_file_count"] == 3
    assert result.rerank["output_file_count"] == 2
    assert result.rerank["kept_files"] == ["pkg/0.py", "pkg/1.py"]
    assert result.rerank["dropped_files"] == ["pkg/2.py"]


def test_search_rerank_fallback_audit_has_consistent_fields(monkeypatch):
    result = search(
        "handler",
        rerank_context(monkeypatch, fallback=True),
        llm=LlmConfig(api_key="test"),
        rerank=True,
        rerank_min_keep=10,
        limit=12,
        trace=False,
    )
    assert len(result.hits) == 12 and result.rerank["status"] == "fallback"
    assert result.rerank["llm_selected_count"] == result.rerank["topped_up_count"] == 0
    assert result.rerank["tier_counts"] == {"high": 0, "medium": 0, "low": 0}
    assert result.rerank["min_keep"] == 10
    assert result.rerank["input_file_count"] == result.rerank["output_file_count"] == 3
    assert result.rerank["dropped_files"] == []


@pytest.mark.parametrize("bad", [-1, True, 1.5, "10"])
def test_search_rejects_invalid_rerank_min_keep(monkeypatch, bad):
    with pytest.raises(ValueError, match="rerank_min_keep"):
        search(
            "handler",
            rerank_context(monkeypatch),
            route="lexical",
            rerank_min_keep=bad,
            trace=False,
        )


def test_lexical_route_remains_exempt_from_rerank_and_min_keep(monkeypatch):
    result = search(
        "handler",
        rerank_context(monkeypatch),
        llm=LlmConfig(api_key="test"),
        route="lexical",
        rerank=True,
        rerank_min_keep=20,
        limit=3,
        trace=False,
    )
    assert len(result.hits) == 3 and result.rerank is None
    assert result.runtime["token_usage"]["llm_calls"] == 0


def test_rerank_prompt_includes_tiered_retention_and_truncation_safeguard():
    from codesense.llm.rerank import PROMPT

    for phrase in (
        "high",
        "medium",
        "low",
        "bounded excerpts",
        "Do NOT drop",
        "each relevant file",
    ):
        assert phrase in PROMPT


def test_parse_selections_stable_sorts_by_relevance_tier():
    from codesense.llm.rerank import _parse_selections

    rows = [
        {"id": sid, "relevance": tier}
        for sid, tier in [(3, "low"), (1, "high"), (4, "medium"), (2, "high"), (5, "medium")]
    ]
    selected = _parse_selections(
        json.dumps({"selected": rows}), {i: i for i in range(1, 6)}, limit=5
    )
    assert [s.symbol_id for s in selected] == [1, 2, 4, 5, 3]


def test_parse_selections_sorts_before_truncating_to_limit():
    from codesense.llm.rerank import _parse_selections

    rows = [
        {"id": sid, "relevance": tier}
        for sid, tier in [(1, "low"), (2, "medium"), (3, "high"), (4, "high")]
    ]
    selected = _parse_selections(
        json.dumps({"selected": rows}), {i: i for i in range(1, 5)}, limit=2
    )
    assert [s.symbol_id for s in selected] == [3, 4]


def test_parse_selections_normalizes_unknown_relevance_and_deduplicates_before_sort():
    from codesense.llm.rerank import _parse_selections

    rows = [
        {"id": 3, "relevance": "low"},
        {"id": True, "relevance": "high"},
        {"id": "1", "relevance": "high"},
        {"id": 999},
        {"id": 1, "relevance": "nonsense", "reason": "x" * 300},
        {"id": 2, "relevance": "HIGH"},
        {"id": 4, "relevance": "high"},
    ]
    selected = _parse_selections(
        json.dumps({"selected": rows}), {1: 10, 2: 20, 3: 30, 4: 20}, limit=3
    )
    assert [(s.symbol_id, s.relevance) for s in selected] == [
        (20, "high"),
        (10, "medium"),
        (30, "low"),
    ]
    assert len(selected[1].reason) == 240


class _FakeSession:
    def __init__(self, payload: object) -> None:
        self._payload = payload
        self.calls = 0

    def post(self, *args, **kwargs):
        self.calls += 1
        payload = self._payload
        if isinstance(payload, Exception):
            raise payload

        class _Response:
            def raise_for_status(self) -> None:
                pass

            def json(self):
                return payload

        return _Response()


def _build_expansion_fixture() -> tuple[EvalContext, Frag]:
    """Build a graph with a normal class, a god class, a focus file, and peripheral noise."""
    elements: dict[int, Element] = {
        # Focus file: statusbar/bar.py with owning class TextBase (id=100) and 4 methods.
        100: Element(100, "TextBase", "class", "statusbar/bar.py", (1, 80)),
        1: Element(1, "paintEvent", "method", "statusbar/bar.py", (10, 20), container="TextBase"),
        2: Element(2, "setText", "method", "statusbar/bar.py", (22, 32), container="TextBase"),
        3: Element(
            3, "_update_elided_text", "method", "statusbar/bar.py", (34, 44), container="TextBase"
        ),
        4: Element(
            4, "_draw_widgets", "method", "statusbar/bar.py", (46, 60), container="TextBase"
        ),
        # God class with 40 members where 2 weak members matched.
        200: Element(200, "GodUtils", "class", "misc/utils.py", (1, 500)),
        201: Element(201, "helper_a", "method", "misc/utils.py", (10, 15), container="GodUtils"),
        202: Element(202, "helper_b", "method", "misc/utils.py", (20, 25), container="GodUtils"),
        # Peripheral single-hit low-score files.
        301: Element(301, "noise_one", "function", "other/a.py", (1, 5)),
        302: Element(302, "noise_two", "function", "other/b.py", (1, 5)),
        303: Element(303, "noise_three", "function", "other/c.py", (1, 5)),
    }
    edges: list[Edge] = [
        Edge(100, 1, "contains"),
        Edge(100, 2, "contains"),
        Edge(100, 3, "contains"),
        Edge(100, 4, "contains"),
        Edge(1, 4, "calls"),  # paintEvent -> _draw_widgets (cluster companion!)
        Edge(200, 201, "contains"),
        Edge(200, 202, "contains"),
    ]
    # Add 38 extra methods to GodUtils so total_members M_C = 40.
    for extra in range(400, 438):
        elements[extra] = Element(
            extra,
            f"util_{extra}",
            "method",
            "misc/utils.py",
            (extra, extra + 1),
            container="GodUtils",
        )
        edges.append(Edge(200, extra, "contains"))

    ctx = EvalContext(
        symbols=InMemorySymbolStore(elements.values()),
        postings=InMemoryPostingIndex({}, total_symbols=len(elements)),
        expansion=InMemoryExpansionTable({}),
        edges=InMemoryEdgeStore(edges),
    )

    # Base Frag contains methods 1, 2, 3 (high), 201, 202 (medium), and 301-303 (low).
    # Neither TextBase (100), GodUtils (200), nor _draw_widgets (4) is in base Frag.
    base_scores = {
        1: 0.95,
        2: 0.90,
        3: 0.85,
        201: 0.55,
        202: 0.50,
        301: 0.30,
        302: 0.25,
        303: 0.20,
    }
    frag = Frag(
        nodes={sid: elements[sid] for sid in base_scores},
        evidence={
            sid: Evidence(
                unit_hits=(
                    UnitHit(unit="q", signal="lexical", detail="match", field="name", score=sc),
                )
            )
            for sid, sc in base_scores.items()
        },
    )
    return ctx, frag


def test_expand_candidates_rolls_up_owner_class_damps_god_class_and_clusters_focus_file():
    ctx, frag = _build_expansion_fixture()
    expanded = expand_candidates(frag, ctx, limit=6, config=ExpansionConfig(pool_margin=4))
    assert 100 in expanded.rollup_added_ids
    assert 200 in expanded.rollup_added_ids
    # Focused TextBase (3 strong members, 4 total) must outscore GodUtils (40 total members).
    assert expanded.addition_scores[100] > expanded.addition_scores[200]
    assert "statusbar/bar.py" in expanded.focus_files
    assert 4 in expanded.cluster_added_ids

    # Hard function target suppresses class roll-up completely.
    fn_only = expand_candidates(
        frag, ctx, limit=6, target=("function",), config=ExpansionConfig(pool_margin=4)
    )
    assert not fn_only.rollup_added_ids


def test_protected_static_select_shields_top3_mrr_and_enforces_source_quotas():
    ctx, frag = _build_expansion_fixture()
    expanded = expand_candidates(frag, ctx, limit=6, config=ExpansionConfig(pool_margin=4))
    selected = protected_static_select(
        expanded, ctx, limit=6, config=ExpansionConfig(pool_margin=4)
    )
    assert len(selected) == 6
    # Top-3 MRR shield preserves original base #1..#3 untouched.
    assert selected[:3] == [1, 2, 3]
    # TextBase (100) and focus-file companion _draw_widgets (4) enter #4-#6,
    # while GodUtils (200) is bounded by the 1-slot quota (limit=6 -> cap=1).
    assert 100 in selected[3:]
    assert 200 not in selected
    assert 4 in selected[3:]


def test_snippet_reader_respects_root_boundary_and_falls_back_cleanly(tmp_path: Path):
    src = tmp_path / "pkg/mod.py"
    src.parent.mkdir(parents=True)
    src.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 30)), encoding="utf-8")
    reader = SnippetReader(tmp_path)
    snippet = reader.read("pkg/mod.py", 2, 25, max_lines=5, max_chars=200)
    assert "line_2 = 2" in snippet and "line_6 = 6" in snippet and "line_7" not in snippet
    # Escaping path falls back to signature + doc without reading outside root.
    fallback = reader.read("../outside.py", 1, 5, signature="def f()", doc="fallback doc")
    assert "def f()" in fallback and "fallback doc" in fallback


def test_snippet_reranker_parses_strict_json_records_usage_and_degrades_safely():
    cfg = LlmConfig(base_url="https://example.invalid/v1", api_key="secret-key", model="test-model")
    candidates = [
        RerankCandidate(1, 10, 1, "function", "a", "a.py", 1, 5, "base", "hit", "def a(): pass"),
        RerankCandidate(2, 20, 2, "function", "b", "b.py", 1, 5, "rollup", "hit", "def b(): pass"),
    ]
    tracker = UsageTracker()
    session = _FakeSession(
        {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "selected": [
                                    {"id": 2, "relevance": "high", "reason": "core handler"},
                                    {"id": 999, "relevance": "low", "reason": "hallucinated id"},
                                ]
                            }
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 500, "completion_tokens": 40},
        }
    )
    outcome = SnippetReranker(cfg, session=session, usage_tracker=tracker).rerank(
        "find core handler", candidates, limit=2
    )
    assert outcome.status == "completed"
    assert [sel.symbol_id for sel in outcome.selections] == [20]
    snap = tracker.snapshot().to_dict()
    assert snap["usage_available"] is True and snap["llm_calls"] == 1
    assert snap["stages"][0]["stage"] == "rerank" and snap["total_tokens"] == 540

    # Transport error degrades to fallback while still counting the attempted call.
    err_tracker = UsageTracker()
    err_outcome = SnippetReranker(
        cfg, session=_FakeSession(RuntimeError("boom")), usage_tracker=err_tracker
    ).rerank("find core handler", candidates, limit=2)
    assert err_outcome.status == "fallback" and err_outcome.selections == ()
    assert err_tracker.calls == 1 and not err_tracker.snapshot().usage_available


def test_search_allows_limit_above_20_and_supports_optional_rerank(monkeypatch, tmp_path: Path):
    elements = {
        i: Element(
            i, f"handler_{i}", "function", f"pkg/f{i}.py", (1, 2), signature=f"def handler_{i}():"
        )
        for i in range(1, 31)
    }
    from codesense.ql.fields import IndexField
    from codesense.ql.store.base import Posting

    ctx = EvalContext(
        symbols=InMemorySymbolStore(elements.values()),
        postings=InMemoryPostingIndex(
            {
                "handler": [Posting(i, IndexField.NAME, 1) for i in range(1, 31)],
            },
            total_symbols=100,
        ),
        expansion=InMemoryExpansionTable({}),
        edges=InMemoryEdgeStore(()),
    )

    # limit=25 works without raising the legacy 20 cap.
    res = search("handler", ctx, route="lexical", limit=25, pool_margin=5, trace=False)
    assert len(res.hits) == 25
    assert res.rerank is None

    # Lexical route never runs LLM snippet rerank even when rerank=True and llm is provided,
    # keeping its original zero-LLM baseline behavior and zero token usage.
    cfg = LlmConfig(base_url="https://example.invalid/v1", api_key="k", model="m")
    rerank_calls = 0

    from codesense.llm.rerank import RerankOutcome, RerankSelection

    def fake_rerank(self, query, candidates, *, limit):
        nonlocal rerank_calls
        rerank_calls += 1
        return RerankOutcome(
            selections=(
                RerankSelection(25, "high", "promoted from pool"),
                RerankSelection(2, "medium", "secondary"),
                RerankSelection(3, "medium", "tertiary"),
                RerankSelection(4, "medium", "fourth"),
                RerankSelection(5, "medium", "fifth"),
            ),
            status="completed",
        )

    monkeypatch.setattr("codesense.llm.rerank.SnippetReranker.rerank", fake_rerank)
    lexical_res = search(
        "handler",
        ctx,
        route="lexical",
        llm=cfg,
        limit=10,
        pool_margin=15,
        rerank=True,
        source_root=tmp_path,
        trace=False,
    )
    assert rerank_calls == 0
    assert len(lexical_res.hits) == 10
    assert lexical_res.rerank is None
    assert lexical_res.pre_rerank_hits == ()
    assert lexical_res.runtime is not None
    assert lexical_res.runtime["token_usage"]["llm_calls"] == 0
    assert lexical_res.runtime["token_usage"]["total_tokens"] == 0

    # Non-lexical routes (e.g. codegen) with rerank=True reorder from the expanded pool
    # and record pre_rerank_hits + audit block.
    monkeypatch.setattr(
        "codesense.llm.ScriptGenerator.generate",
        lambda *a, **k: 'answer = match(["handler"])',
    )
    reranked = search(
        "handler",
        ctx,
        route="codegen",
        llm=cfg,
        limit=10,
        pool_margin=15,
        rerank=True,
        source_root=tmp_path,
        trace=False,
    )
    assert rerank_calls == 1
    assert reranked.hits[0].symbol_id == 25
    assert len(reranked.hits) == 10  # default count floor, independent from LLM tiers
    assert len(reranked.pre_rerank_hits) == 10
    assert reranked.rerank is not None
    assert reranked.rerank["status"] == "completed_topped_up"
    assert reranked.rerank["input_candidates"] == 25
    assert reranked.rerank["output_count"] == 10


def test_starved_codegen_backfills_before_rerank_and_does_not_repad_after(monkeypatch, tmp_path):
    """A starved codegen pool (< limit) must backfill before rerank so the
    reranker can promote lexical gold hits and still denoise below limit."""
    from codesense.llm.rerank import RerankOutcome, RerankSelection
    from codesense.ql.fields import IndexField
    from codesense.ql.store.base import Posting

    elements = [
        Element(i, f"impl_{i}", "class", f"pkg/impl_{i}.java", (1, 5), signature=f"class impl_{i}")
        for i in range(1, 4)
    ] + [
        Element(
            i,
            f"reader_{i}",
            "class",
            f"pkg/reader_{i}.java",
            (1, 5),
            signature=f"class reader_{i}",
        )
        for i in range(4, 14)
    ]
    ctx = EvalContext(
        symbols=InMemorySymbolStore(elements),
        postings=InMemoryPostingIndex(
            {
                "worksheet": [Posting(i, IndexField.NAME, 1) for i in range(1, 4)],
                "reader": [Posting(i, IndexField.NAME, 1) for i in range(4, 14)],
            },
            total_symbols=100,
        ),
        expansion=InMemoryExpansionTable({}),
        edges=InMemoryEdgeStore(()),
    )
    # Narrow script only matches "worksheet" (3 hits < limit=10), missing "reader" hits.
    monkeypatch.setattr(
        "codesense.llm.ScriptGenerator.generate",
        lambda *a, **k: 'answer = match(["worksheet"])',
    )
    seen_candidates: list[RerankCandidate] = []

    def fake_rerank(self, query, candidates, *, limit):
        seen_candidates.extend(candidates)
        # Promote a backfilled reader hit to #1 and keep 6/10 items (denoising 4).
        by_sid = {c.symbol_id: c for c in candidates}
        assert 4 in by_sid and by_sid[4].source == "backfill"
        return RerankOutcome(
            selections=(
                RerankSelection(4, "high", "reader instantiates worksheet"),
                RerankSelection(1, "high", "primary worksheet impl"),
                RerankSelection(2, "medium", "secondary worksheet impl"),
                RerankSelection(3, "medium", "tertiary worksheet impl"),
                RerankSelection(5, "low", "helper reader"),
                RerankSelection(6, "low", "secondary reader"),
            ),
            status="completed",
        )

    monkeypatch.setattr("codesense.llm.rerank.SnippetReranker.rerank", fake_rerank)
    res = search(
        "worksheet reader",
        ctx,
        route="codegen",
        llm=LlmConfig(api_key="test"),
        limit=10,
        pool_margin=5,
        rerank=True,
        rerank_min_keep=5,
        source_root=tmp_path,
        trace=False,
    )
    assert len(seen_candidates) == 10
    assert {c.symbol_id for c in seen_candidates if c.source == "backfill"} == set(range(4, 11))
    assert len(res.pre_rerank_hits) == 10
    assert [h.symbol_id for h in res.hits] == [4, 1, 2, 3, 5, 6]
    assert res.hits[0].rank == 1 and res.hits[0].why.startswith("rerank:high:")
    assert res.rerank is not None and res.rerank["status"] == "completed"
    assert res.rerank["input_candidates"] == 10 and res.rerank["output_count"] == 6
    assert res.supplementation is not None and res.supplementation.attempted is True
    assert [h.symbol_id for h in res.supplementation.primary_hits] == [1, 2, 3]
    assert res.supplementation.supplemented_symbol_ids == tuple(range(4, 11))

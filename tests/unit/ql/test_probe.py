"""Probe facts must describe executable retrieval, not unfiltered postings."""

from collections import Counter
from dataclasses import replace

import pytest

from codesense.ql import Edge, Element, IndexField
from codesense.ql.context import EvalContext
from codesense.ql.store import (
    Expansion,
    InMemoryEdgeStore,
    InMemoryExpansionTable,
    InMemoryPostingIndex,
    InMemorySymbolStore,
    Posting,
)


def context(postings=None, expansion=None, edges=()):
    return EvalContext(
        symbols=InMemorySymbolStore(
            [
                Element(
                    i, f"symbol{i}", "class" if i % 2 else "function", f"src/nested/{i}.py", (1, 2)
                )
                for i in range(1, 1001)
            ]
        ),
        postings=InMemoryPostingIndex(postings or {}, total_symbols=1000),
        expansion=InMemoryExpansionTable(expansion or {}),
        edges=InMemoryEdgeStore(edges),
    )


def probe_input(*terms, query=""):
    from codesense.ql.probe import ProbeConcept, ProbeInput, ProbeTerm

    return ProbeInput(
        query, (ProbeConcept("subject", "core", tuple(ProbeTerm(t, 1.0) for t in terms)),)
    )


def test_probe_distinguishes_raw_df_from_eligible_df_when_filtered_to_zero():
    from codesense.ql.probe import probe_brief

    ctx = context(
        {"common": [Posting(i, IndexField.NAME) for i in range(1, 801)]},
        {"unindexed": [Expansion("common", 0.8, "prefix")]},
    )
    result = probe_brief(probe_input("unindexed"), ctx)
    term = result.terms[0]
    assert (term.raw_df, term.eligible_df, term.eligible_icf, term.status) == (800, 0, 0.0, "miss")
    assert result.zero_hits and result.core_zero_hits


def test_probe_selectivity_uses_eligible_coverage_not_max_surface_icf():
    from codesense.ql.probe import probe_brief

    ctx = context(
        {
            "common": [Posting(i, IndexField.NAME) for i in range(1, 801)],
            "rare": [Posting(900, IndexField.NAME)],
        },
        {"common": [Expansion("rare", 0.8, "prefix")]},
    )
    term = probe_brief(probe_input("common"), ctx).terms[0]
    assert term.eligible_df == 801 and term.raw_df == 801
    assert term.eligible_icf == pytest.approx(0.03212249463858744)
    assert term.selectivity == "generic"
    assert max(s.icf_ratio for s in term.landed_surfaces) == 1.0


def test_probe_surfaces_unlisted_high_signal_query_terms():
    from codesense.ql.probe import probe_brief

    ctx = context(
        {
            "cache": [Posting(1, IndexField.NAME)],
            "prioritized": [Posting(2, IndexField.NAME)],
            "common": [Posting(i, IndexField.NAME) for i in range(1, 801)],
        }
    )
    report = probe_brief(probe_input("cache", query="Find the prioritized common cache"), ctx)
    assert [t.value for t in report.unlisted_query_terms] == ["prioritized"]


def test_probe_deduplicates_case_variants_of_unlisted_query_terms():
    from codesense.ql.probe import probe_brief

    ctx = context({"prioritized": [Posting(1, IndexField.NAME)]})
    report = probe_brief(probe_input("cache", query="Find prioritized PRIORITIZED"), ctx)
    assert [t.value for t in report.unlisted_query_terms] == ["prioritized"]


def test_probe_marks_truncated_examples_for_unlisted_query_terms():
    from codesense.ql.probe import ProbeConfig, probe_brief

    ctx = context({"prioritized": [Posting(i, IndexField.NAME) for i in range(1, 6)]})
    report = probe_brief(
        probe_input("cache", query="Find prioritized"), ctx, ProbeConfig(max_examples_per_term=1)
    )
    assert len(report.unlisted_query_terms[0].examples) == 1
    assert report.truncated and "term_examples" in report.truncation_reasons


def test_probe_marks_shortened_paths_but_preserves_audit_identity():
    from codesense.ql.probe import ProbeConfig, probe_brief

    path = "src/deeply/nested/project/module.py"
    ctx = context({"cache": [Posting(1, IndexField.NAME)]})
    ctx = replace(ctx, symbols=InMemorySymbolStore([Element(1, "Cache", "class", path, (1, 2))]))
    report = probe_brief(probe_input("cache"), ctx, ProbeConfig(max_path_chars=12))
    assert report.truncated and "paths" in report.truncation_reasons
    assert path not in report.render_for_prompt()
    assert report.to_dict()["base_preview"][0]["file"] == path


def test_probe_reuses_single_term_resolver_without_redundant_lookups():
    from codesense.ql.probe import ProbeConcept, ProbeInput, ProbeTerm, probe_brief

    class CountedPostings(InMemoryPostingIndex):
        def __init__(self):
            super().__init__({"cache": [Posting(1, IndexField.NAME)]}, total_symbols=1000)
            self.lookups = Counter()

        def lookup(self, term):
            self.lookups[term] += 1
            return super().lookup(term)

    postings = CountedPostings()
    ctx = replace(context(), postings=postings)
    report = probe_brief(
        ProbeInput(
            "cache",
            tuple(
                ProbeConcept(n, r, (ProbeTerm("cache", 1),))
                for n, r in (("subject", "core"), ("background", "context"))
            ),
        ),
        ctx,
    )
    assert all(v == 1 for v in postings.lookups.values())
    assert len(report.base_preview) == 1
    assert report.base_preview[0].score == pytest.approx(0.5)
    assert [c.hits for c in report.concepts] == [1, 1]


def test_probe_surface_statistics_do_not_rescan_postings_for_each_hit():
    from codesense.ql.probe import probe_brief

    class CountedInfo(InMemoryPostingIndex):
        calls = 0

        def term_info(self, term):
            self.calls += 1
            return super().term_info(term)

    postings = CountedInfo(
        {"cache": [Posting(i, IndexField.NAME) for i in range(1, 101)]}, total_symbols=1000
    )
    report = probe_brief(probe_input("cache"), replace(context(), postings=postings))
    assert report.terms[0].eligible_df == 100
    assert postings.calls <= 4  # table collection + one surface + concept + core


def test_probe_graph_digest_preserves_edge_direction_confidence_and_full_relative_path():
    from codesense.ql.probe import ProbeConfig, probe_brief

    edges = [
        Edge(1, i, kind, confidence=0.6 + i / 100)
        for i, kind in enumerate(
            ("contains", "calls", "references", "implements", "overrides", "extends"), 2
        )
    ]
    edges.append(Edge(8, 1, "calls", confidence=0.9))
    ctx = context({"cache": [Posting(1, IndexField.NAME)]}, edges=edges)

    class NoDegree(InMemoryEdgeStore):
        def degree(self, *args, **kwargs):
            raise AssertionError("probe must not scan degree")

    ctx = replace(ctx, edges=NoDegree(edges))
    result = probe_brief(probe_input("cache"), ctx)
    evidence = result.graph_digest[0].evidence
    assert {e.edge for e in evidence} == {
        "contains",
        "calls",
        "references",
        "implements",
        "overrides",
        "extends",
    }
    assert any(
        e.direction == "in" and e.source.symbol_id == 8 and e.target.symbol_id == 1
        for e in evidence
    )
    assert any(
        e.direction == "out" and e.source.file == "src/nested/1.py" and e.confidence == 0.62
        for e in evidence
    )
    limited = probe_brief(probe_input("cache"), ctx, ProbeConfig(max_edges_scanned_per_dir=2))
    assert limited.truncated and any("hub" in r for r in limited.truncation_reasons)
    assert not any(e.direction == "out" for e in limited.graph_digest[0].evidence)


def test_probe_handles_zero_hits_and_enforces_rendered_char_budget():
    from codesense.ql.probe import ProbeConcept, ProbeConfig, ProbeInput, ProbeTerm, probe_brief

    ctx = context({"cache": [Posting(1, IndexField.NAME)]})
    report = probe_brief(probe_input("cache"), ctx, ProbeConfig(max_rendered_chars=120))
    text = report.render_for_prompt()
    assert len(text) <= 120 and "[Probe output truncated:" in text
    assert report.truncated and report.to_dict()["truncated"]
    assert text == report.render_for_prompt()
    empty = probe_brief(probe_input("missing"), ctx)
    assert empty.zero_hits and empty.core_zero_hits and empty.all_concepts_zero_hits
    context_only = probe_brief(
        ProbeInput(
            "missing cache",
            (
                ProbeConcept("core", "core", (ProbeTerm("missing", 1.0),)),
                ProbeConcept("ctx", "context", (ProbeTerm("cache", 0.8),)),
            ),
        ),
        ctx,
    )
    assert context_only.zero_hits and context_only.core_zero_hits
    assert not context_only.all_concepts_zero_hits


@pytest.mark.parametrize("with_edges", [False, True])
def test_successful_probe_audit_is_json_serializable_without_full_elements(with_edges):
    import json

    from codesense.ql.probe import probe_brief

    ctx = context(
        {"cache": [Posting(1, IndexField.NAME)]}, edges=(Edge(1, 2, "calls"),) if with_edges else ()
    )
    report = probe_brief(probe_input("cache"), ctx)
    audit = json.loads(json.dumps(report.to_dict()))
    assert audit["terms"][0]["examples"][0]["symbol_id"] == 1
    symbol = audit["terms"][0]["examples"][0]
    assert symbol["file"] == "src/nested/1.py"
    assert not {"modifiers", "signature", "doc"}.intersection(symbol)
    if with_edges:
        evidence = audit["graph_digest"][0]["evidence"][0]
        assert evidence["source"]["symbol_id"] == 1
        assert evidence["target"]["symbol_id"] == 2


def test_probe_applies_term_budget_by_role_then_weight_across_concepts():
    from codesense.ql.probe import ProbeConcept, ProbeConfig, ProbeInput, ProbeTerm, probe_brief

    source = ProbeInput(
        "",
        (
            ProbeConcept("low", "core", (ProbeTerm("low", 0.1),)),
            ProbeConcept("high", "core", (ProbeTerm("high", 1),)),
        ),
    )
    report = probe_brief(source, context(), ProbeConfig(max_brief_terms=1))
    assert [t.value for t in report.terms] == ["high"]
    assert report.truncated and report.concepts[0].truncated


def test_probe_marks_example_preview_and_neighbor_budget_truncation():
    from codesense.ql.probe import ProbeConfig, probe_brief

    ctx = context(
        {"cache": [Posting(i, IndexField.NAME) for i in range(1, 6)]},
        edges=[Edge(1, i, "references") for i in range(6, 10)],
    )
    report = probe_brief(
        probe_input("cache"),
        ctx,
        ProbeConfig(
            max_examples_per_term=1,
            max_base_candidates=1,
            max_graph_anchors=1,
            max_total_neighbors=1,
        ),
    )
    assert {"term_examples", "base_preview", "graph_anchors", "total_neighbors"} <= set(
        report.truncation_reasons
    )


@pytest.mark.parametrize(
    "name,value",
    [
        ("max_total_terms", True),
        ("max_graph_anchors", -1),
        ("max_rendered_chars", 12),
        ("example_min_icf", float("nan")),
    ],
)
def test_probe_config_rejects_invalid_budgets(name, value):
    from codesense.ql.probe import ProbeConfig

    with pytest.raises(ValueError):
        ProbeConfig(**{name: value})

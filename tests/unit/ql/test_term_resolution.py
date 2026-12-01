"""Exact-first grounding shared by compilation and execution."""

from __future__ import annotations

import pytest

from codesense.ql import Element, IndexField
from codesense.ql.context import EvalContext
from codesense.ql.store import (
    Expansion,
    InMemoryEdgeStore,
    InMemoryExpansionTable,
    InMemoryPostingIndex,
    InMemorySymbolStore,
    Posting,
)
from codesense.ql.term_resolution import (
    TermResolver,
    resolved_postings,
    resolved_surfaces,
    resolved_symbol_ids,
)


def context(
    postings: dict[str, list[Posting]],
    expansion: dict[str, list[Expansion]],
    elements: tuple[Element, ...] = (),
) -> EvalContext:
    return EvalContext(
        symbols=InMemorySymbolStore(elements),
        postings=InMemoryPostingIndex(postings, total_symbols=10),
        expansion=InMemoryExpansionTable(expansion),
        edges=InMemoryEdgeStore(()),
    )


def test_out_of_vocabulary_term_resolves_to_a_project_surface() -> None:
    ctx = context(
        {"buf": [Posting(1, IndexField.NAME)]},
        {"buffer": [Expansion("buf", 0.9, "prefix")]},
    )

    assert [surface.target for surface in resolved_surfaces("buffer", ctx)] == ["buf"]
    assert resolved_symbol_ids("buffer", ctx) == frozenset({1})


def test_query_term_is_casefolded_before_exact_lookup() -> None:
    ctx = context(
        {"yamllines": [Posting(1, IndexField.NAME)]},
        {},
    )

    assert [surface.target for surface in resolved_surfaces("YamlLines", ctx)] == ["yamllines"]
    assert resolved_symbol_ids("YAMLLINES", ctx) == frozenset({1})


def test_exact_surface_is_first_and_wins_duplicate_targets() -> None:
    ctx = context(
        {
            "buffer": [Posting(1, IndexField.NAME)],
            "buf": [Posting(2, IndexField.NAME)],
        },
        {
            "buffer": [
                Expansion("buffer", 0.99, "prefix"),
                Expansion("buf", 0.8, "prefix"),
                Expansion("buf", 0.7, "subseq"),
            ]
        },
    )

    surfaces = resolved_surfaces("buffer", ctx)

    assert [(item.target, item.reason) for item in surfaces] == [
        ("buffer", "exact"),
        ("buf", "prefix"),
    ]


def test_missing_expansion_targets_are_ignored_in_stable_order() -> None:
    ctx = context(
        {
            "buf": [Posting(2, IndexField.NAME)],
            "buffered": [Posting(3, IndexField.DOC)],
        },
        {
            "buffer": [
                Expansion("missing", 0.99, "ctx"),
                Expansion("buf", 0.9, "prefix"),
                Expansion("buffered", 0.8, "subseq"),
            ]
        },
    )

    assert [item.target for item in resolved_surfaces("buffer", ctx)] == ["buf", "buffered"]


def test_postings_are_deduplicated_by_symbol_and_field() -> None:
    duplicate = Posting(1, IndexField.NAME)
    ctx = context(
        {
            "buffer": [duplicate],
            "buf": [duplicate, duplicate, Posting(1, IndexField.DOC)],
        },
        {"buffer": [Expansion("buf", 0.9, "prefix")]},
    )

    assert resolved_postings("buffer", ctx) == (
        Posting(1, IndexField.NAME),
        Posting(1, IndexField.DOC),
    )


def test_one_resolver_reuses_query_local_results() -> None:
    ctx = context(
        {"buf": [Posting(1, IndexField.NAME)]},
        {"buffer": [Expansion("buf", 0.9, "prefix")]},
    )
    resolver = TermResolver(ctx)

    first = resolver.postings("buffer")
    second = resolved_postings("buffer", ctx, resolver=resolver)

    assert first is second


def _annotated_context(
    *rules: Expansion,
    query: str = "@RequestMapping",
    languages: tuple[str, ...] = ("java", "python"),
) -> EvalContext:
    elements = tuple(
        Element(symbol_id, "handler", "function", "handler", (1, 2), language=language)
        for symbol_id, language in enumerate(languages, start=1)
    )
    return context(
        {
            "@GetMapping": [
                Posting(element.symbol_id, IndexField.ANNOTATION) for element in elements
            ]
        },
        {query: list(rules)},
        elements,
    )


def test_exact_shared_spelling_can_match_both_languages() -> None:
    resolver = TermResolver(_annotated_context(Expansion("@GetMapping", 1.0, "meta", "java")))

    assert resolver.symbol_ids("@GetMapping") == frozenset({1, 2})
    assert [hit.surface.reason for hit in resolver.resolved_postings("@GetMapping")] == [
        "exact",
        "exact",
    ]


def test_scoped_rules_with_same_target_do_not_overwrite_each_other() -> None:
    java_rule = Expansion("@GetMapping", 1.0, "meta", "java")
    python_rule = Expansion("@GetMapping", 0.8, "framework", "python")
    resolver = TermResolver(_annotated_context(java_rule, python_rule))

    assert resolver.surfaces("@RequestMapping") == (java_rule, python_rule)
    assert resolver.postings("@RequestMapping") == (
        Posting(1, IndexField.ANNOTATION),
        Posting(2, IndexField.ANNOTATION),
    )
    assert resolver.symbol_ids("@RequestMapping") == frozenset({1, 2})


@pytest.mark.parametrize("languages", [("python",), ("",)])
def test_no_eligible_language_posting_means_ungrounded(languages: tuple[str, ...]) -> None:
    rule = Expansion("@GetMapping", 1.0, "meta", "java")
    resolver = TermResolver(_annotated_context(rule, languages=languages))

    assert resolver.surfaces("@RequestMapping") == ()
    assert resolver.postings("@RequestMapping") == ()
    assert resolver.symbol_ids("@RequestMapping") == frozenset()


def test_highest_expansion_score_wins_with_a_stable_reason_tie_break() -> None:
    high = Expansion("@GetMapping", 0.9, "a-meta", "java")
    resolver = TermResolver(
        _annotated_context(
            Expansion("@GetMapping", 0.9, "z-meta"),
            high,
            Expansion("@GetMapping", 0.8, "earlier", "java"),
        )
    )

    assert [
        (hit.posting.symbol_id, hit.surface.reason)
        for hit in resolver.resolved_postings("@RequestMapping")
    ] == [(1, "a-meta"), (2, "z-meta")]


def test_different_targets_retain_independent_resolved_postings() -> None:
    posting = Posting(1, IndexField.NAME)
    ctx = context(
        {"buffer": [posting], "buf": [posting]},
        {"buffer": [Expansion("buf", 0.9, "prefix")]},
    )

    assert [hit.surface.target for hit in TermResolver(ctx).resolved_postings("buffer")] == [
        "buffer",
        "buf",
    ]

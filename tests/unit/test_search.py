"""Unit tests for the search entry point.

The lexical route needs no model, so it carries most of these. What matters
about the LLM routes is not what they return but that **a failure degrades
instead of crashing** -- a search that dies because an endpoint returned 401 is
worse than one that quietly does less.
"""

from __future__ import annotations

import importlib
import inspect
import json
from collections.abc import Sequence
from dataclasses import replace

import pytest

from codesense.index import Index
from codesense.llm import QueryUnderstandingResult
from codesense.ql.frag import Evidence, Frag, UnitHit, Verdict
from codesense.ql.judge import JudgeItem
from codesense.ql.operators import intent, score_of
from codesense.search import (
    ROUTES,
    Hit,
    SearchResult,
    _cohere,
    _rank,
    representative_vocabulary,
    search,
)
from tests.unit.test_index import make_index

#: Filler symbols, so ICF means something.
#:
#: Not padding for its own sake: `icf_ratio` is ``log(N/df)/log(N)``, so in a
#: two-symbol index a term on both symbols scores exactly zero and every hit is
#: discarded. Ranking cannot be tested at all without a corpus to be rare
#: *within*.
FILLER = 30


class TestRepresentativeVocabulary:
    def test_filters_low_frequency_terms_before_the_prompt(self) -> None:
        assert representative_vocabulary(
            (("common", 9), ("useful", 2), ("singleton", 1)),
            limit=2,
            min_df=2,
        ) == [("common", 9), ("useful", 2)]

    def test_stops_consuming_once_the_limit_is_reached(self) -> None:
        consumed: list[str] = []

        def vocabulary():  # type: ignore[no-untyped-def]
            for item in (("first", 9), ("second", 8), ("unused", 7)):
                consumed.append(item[0])
                yield item

        assert representative_vocabulary(vocabulary(), limit=2, min_df=2) == [
            ("first", 9),
            ("second", 8),
        ]
        assert consumed == ["first", "second"]

    def test_zero_limit_consumes_nothing(self) -> None:
        consumed = False

        def vocabulary():  # type: ignore[no-untyped-def]
            nonlocal consumed
            consumed = True
            yield ("unused", 7)

        assert representative_vocabulary(vocabulary(), limit=0, min_df=2) == []
        assert consumed is False


class Exploding:
    """LLM-shaped object whose first endpoint access fails."""

    model = "boom"

    def __getattr__(self, name: str) -> object:
        raise RuntimeError("endpoint is down")


class CountingJudge:
    """Keep every candidate while recording each element submitted to intent."""

    def __init__(self) -> None:
        self.items: list[JudgeItem] = []
        self.concepts: list[str] = []

    def judge(self, concept: str, items: Sequence[JudgeItem]) -> dict[int, Verdict]:
        self.concepts.append(concept)
        self.items.extend(items)
        return {item.symbol_id: Verdict("test", "yes", f"matches {concept}", 1.0) for item in items}


def scored_frag(ctx, scores: Sequence[float]) -> Frag:  # type: ignore[no-untyped-def]
    """Build a candidate fragment whose aggregate scores are controlled by the test."""
    symbol_ids = tuple(range(1, len(scores) + 1))
    return Frag(
        nodes=ctx.symbols.get_many(symbol_ids),
        evidence={
            symbol_id: Evidence(
                unit_hits=(UnitHit("query", Evidence.COMBINED, "controlled", score=score),)
            )
            for symbol_id, score in zip(symbol_ids, scores, strict=True)
        },
    )


def make_searchable_index() -> Index:
    index = make_index()
    symbols = index.payload["symbols"]
    postings = index.payload["postings"]
    index.payload["edges"].extend(
        [
            {
                "source_id": 1,
                "target_id": 3,
                "kind": "in_file",
                "site": [10, 1],
                "confidence": 1.0,
                "provenance": "source_path",
            },
            {
                "source_id": 2,
                "target_id": 3,
                "kind": "in_file",
                "site": [20, 1],
                "confidence": 1.0,
                "provenance": "source_path",
            },
        ]
    )
    first_filler_id = max(symbol["symbol_id"] for symbol in symbols) + 1
    for i in range(first_filler_id, first_filler_id + FILLER):
        symbols.append(
            {
                "symbol_id": i,
                "name": f"Unrelated{i}",
                "kind": "class",
                "file": f"b/U{i}.java",
                "span": [1, 2],
                "signature": "",
                "container": "io.y",
                "doc": "",
                "language": "java",
                "modifiers": [],
            }
        )
        postings.setdefault("unrelated", []).append({"symbol_id": i, "field": "name", "tf": 1})
    index.payload["declaration_count"] += FILLER
    return index


def test_public_search_defaults_to_twenty() -> None:
    from codesense import Project

    project = Project(make_searchable_index())
    assert len(project.search("unrelated", route="lexical", trace=False)) == 20
    assert len(search("unrelated", project.context, route="lexical", trace=False)) == 20


@pytest.mark.parametrize("limit", [21, -1, True, 1.5, "1", None])
def test_codegen_rejects_invalid_limit_before_llm(ctx, limit, codegen_route) -> None:
    with pytest.raises(ValueError, match="20"):
        search("alloc", ctx, route=codegen_route, limit=limit, llm=Exploding(), trace=False)


def test_codegen_runtime_caps_candidates_at_twenty(ctx, monkeypatch, codegen_route) -> None:
    from codesense.search import _codegen

    source = (
        'answer = eval_unit(QueryUnit("q", satisfiers='
        '(LexicalSatisfier(terms=(Term("unrelated"),)),)), ctx)'
    )
    monkeypatch.setattr("codesense.llm.ScriptGenerator.generate", lambda *a, **k: source)
    frag, _, _, _ = _codegen("unrelated", ctx, "", (), object(), None, False, False, 7, None)
    assert len(frag) == 20
    assert (
        len(search("unrelated", ctx, route=codegen_route, llm=object(), limit=7, trace=False)) == 7
    )
    assert not search(
        "unrelated", ctx, route=codegen_route, llm=object(), limit=0, trace=False
    ).hits


@pytest.mark.parametrize("lexical_count,expected", [(10, 10), (8, 8), (6, 6)])
def test_codegen_backfill_preserves_primary_and_appends_lexical(
    monkeypatch, lexical_count, expected, codegen_route
) -> None:
    ctx = make_file_target_context(())
    module = importlib.import_module("codesense.search")
    primary = scored_frag(ctx, [0.1] * 6)
    lexical = scored_frag(ctx, [1.0] * lexical_count)
    calls = []
    monkeypatch.setattr(module, "_codegen", lambda *a, **k: (primary, "original", [], ()))

    def retrieve(*args):
        calls.append(args)
        return lexical, "lexical script", [], ()

    monkeypatch.setattr(module, "_lexical", retrieve)
    result = search(
        "allocate", ctx, route=codegen_route, llm=object(), limit=10, target="method", trace=False
    )
    assert [h.symbol_id for h in result] == list(range(1, expected + 1))
    assert [h.rank for h in result] == list(range(1, expected + 1))
    assert result.hits[0].score == 0.1
    assert result.script == "original"
    assert result.route == codegen_route
    assert len(calls) == 1 and calls[0][5] == ("method", "constructor")
    assert len(result.supplementation.primary_hits) == 6
    assert result.supplementation.supplemented_symbol_ids == tuple(range(7, expected + 1))


def test_codegen_backfill_judges_only_new_candidates_once(monkeypatch, codegen_route) -> None:
    class RejectTwo(CountingJudge):
        def judge(self, concept, items):
            verdicts = super().judge(concept, items)
            return {
                sid: replace(v, label="no" if sid in {7, 8} else "yes")
                for sid, v in verdicts.items()
            }

    judge = RejectTwo()
    ctx = replace(make_file_target_context(()), judge=judge)
    module = importlib.import_module("codesense.search")
    monkeypatch.setattr(
        module, "_codegen", lambda *a, **k: (scored_frag(ctx, [0.1] * 6), "original", [], ())
    )
    monkeypatch.setattr(
        module, "_lexical", lambda *a, **k: (scored_frag(ctx, [1.0] * 20), "", [], ())
    )
    result = search(
        "allocate", ctx, route=codegen_route, llm=object(), limit=10, judge=True, trace=False
    )
    assert [h.symbol_id for h in result] == [1, 2, 3, 4, 5, 6, 9, 10]
    assert sorted(i.symbol_id for i in judge.items) == [7, 8, 9, 10]
    assert judge.concepts == ["allocate"]


@pytest.mark.parametrize("full", [False, True])
def test_codegen_backfill_failure_retains_primary_and_full_result_skips(
    monkeypatch,
    full,
    codegen_route,
) -> None:
    ctx = make_file_target_context(())
    module = importlib.import_module("codesense.search")
    monkeypatch.setattr(
        module,
        "_codegen",
        lambda *a, **k: (scored_frag(ctx, [0.1] * (10 if full else 6)), "original", [], ()),
    )
    calls = []

    def fail(*args):
        calls.append(args)
        raise RuntimeError("lexical failed")

    monkeypatch.setattr(module, "_lexical", fail)
    result = search("allocate", ctx, route=codegen_route, llm=object(), limit=10, trace=False)
    assert len(result) == (10 if full else 6)
    assert result.route == codegen_route and result.script == "original"
    assert len(calls) == (0 if full else 1)
    assert result.supplementation.attempted is (not full)
    assert result.supplementation.error == (None if full else "RuntimeError: lexical failed")


def test_codegen_backfill_deduplicates_files_but_keeps_members(ctx, monkeypatch) -> None:
    from codesense.search import _backfill_codegen

    file = ctx.symbols.get(3)
    duplicate = replace(file, symbol_id=40, file="./a\\Pooled.java")
    other = replace(file, symbol_id=41, file="Other.java")
    lexical = Frag(nodes={3: file, 40: duplicate, 41: other, 2: ctx.symbols.get(2)})
    module = importlib.import_module("codesense.search")
    monkeypatch.setattr(module, "_lexical", lambda *a: (lexical, "", [], ()))
    primary = [Hit(1, 3, file.name, "file", file.file, 1, 0.1)]
    hits, state, _ = _backfill_codegen(
        primary,
        "alloc",
        ctx,
        project="",
        vocabulary=(),
        target=("file", "method"),
        limit=4,
        judge=False,
        progress=None,
    )
    assert [hit.symbol_id for hit in hits] == [3, 2, 41]
    assert state.supplemented_symbol_ids == (2, 41)


def test_codegen_route_fallback_is_not_counted_as_backfill(ctx) -> None:
    result = search("alloc", ctx, llm=Exploding(), trace=False)
    assert result.route == "lexical" and result.supplementation is None


def make_file_target_context(owners: Sequence[int]):  # type: ignore[no-untyped-def]
    """Build a realistic large declaration population with controlled file aggregation."""
    declaration_count = 1000
    file_count = max(owners, default=-1) + 1
    symbols = [
        {
            "symbol_id": symbol_id,
            "name": f"alloc{symbol_id}" if symbol_id <= len(owners) else f"Other{symbol_id}",
            "kind": "method",
            "file": (
                f"src/F{owners[symbol_id - 1]}.java"
                if symbol_id <= len(owners)
                else f"src/Other{symbol_id}.java"
            ),
            "span": [1, 2],
            "signature": "",
            "container": "demo",
            "doc": "",
            "language": "java",
            "modifiers": [],
        }
        for symbol_id in range(1, declaration_count + 1)
    ]
    symbols.extend(
        {
            "symbol_id": declaration_count + file_index + 1,
            "name": f"F{file_index}.java",
            "kind": "file",
            "file": f"src/F{file_index}.java",
            "span": [1, 2],
            "signature": "",
            "container": "",
            "doc": "",
            "language": "java",
            "modifiers": [],
        }
        for file_index in range(file_count)
    )
    index = make_index()
    index.payload = {
        "symbols": symbols,
        "postings": {
            "alloc": [
                {"symbol_id": symbol_id, "field": "name", "tf": 1}
                for symbol_id in range(1, len(owners) + 1)
            ]
        },
        "edges": [
            {
                "source_id": symbol_id,
                "target_id": declaration_count + owner + 1,
                "kind": "in_file",
                "site": [1, 1],
                "confidence": 1.0,
                "provenance": "source_path",
            }
            for symbol_id, owner in enumerate(owners, 1)
        ],
        "declaration_count": declaration_count,
    }
    return index.to_context()


def planned_understanding(*, target: object = (), concept: str = "") -> QueryUnderstandingResult:
    targets = [target] if isinstance(target, str) else list(target)  # type: ignore[arg-type]
    return QueryUnderstandingResult.model_validate(
        {
            "units": [
                {
                    "name": "allocation",
                    "concept": "allocation code",
                    "query_terms": ["alloc"],
                    "terms": [
                        {
                            "value": "alloc",
                            "source": "literal",
                            "weight": 1.0,
                            "related_query_terms": ["alloc"],
                            "reason": "literal query term",
                        }
                    ],
                }
            ],
            "relations": [],
            "targets": targets,
            "annotations": [],
            "criterion": concept or "matches allocation code",
        }
    )


@pytest.mark.parametrize("route", ["planned", "ultra-codegen"])
def test_understand_query_shares_bounded_vocabulary_and_record(monkeypatch, route):
    module = importlib.import_module("codesense.search")
    calls, events = [], []
    understood = planned_understanding(target="file")

    def understand(self, query, project, vocabulary):
        calls.append((query, project, vocabulary))
        return understood

    monkeypatch.setattr("codesense.llm.QueryUnderstanding.understand", understand)
    ticks = iter([10.0, 10.25])
    monkeypatch.setattr(module.time, "perf_counter", lambda: next(ticks))
    vocabulary = [(f"term{i}", 2) for i in range(1201)]
    result, record = module._understand_query(
        "find files",
        "demo",
        vocabulary,
        object(),
        lambda event, **fields: events.append((event, fields)),
        route=route,
    )
    assert calls == [("find files", "demo", vocabulary[:1200])]
    assert result is understood
    assert record == {
        "status": "completed",
        "elapsed": 0.25,
        "result": understood.model_dump(mode="json"),
        "error": None,
    }
    assert json.loads(json.dumps(record))["result"]["targets"] == ["file"]
    assert [event for event, _ in events] == [
        f"{route}.understand.start",
        f"{route}.understand.done",
    ]
    assert events[1][1]["terms"] == 1 and events[1][1]["elapsed"] == 0.25


def test_understand_query_records_unusable_output(monkeypatch):
    module = importlib.import_module("codesense.search")
    monkeypatch.setattr("codesense.llm.QueryUnderstanding.understand", lambda *args, **kwargs: None)
    result, record = module._understand_query(
        "q",
        "",
        (),
        object(),
        None,
        route="ultra-codegen",
    )
    assert result is None and record["status"] == "failed"
    assert record["result"] is None and record["elapsed"] >= 0
    assert record["error"] == "query understanding returned no usable result"


@pytest.fixture
def ctx():  # type: ignore[no-untyped-def]
    return make_searchable_index().to_context()


@pytest.fixture(params=["codegen", "ultra-codegen"])
def codegen_route(request, monkeypatch):
    if request.param == "ultra-codegen":
        monkeypatch.setattr(
            "codesense.llm.QueryUnderstanding.understand",
            lambda *args, **kwargs: planned_understanding(),
        )
    return request.param


@pytest.mark.parametrize(
    "understand_state,valid,actual",
    [
        ("ok", True, "ultra-codegen"),
        ("none", True, "codegen"),
        ("raises", True, "codegen"),
        ("none", False, "lexical"),
        ("ok", False, "lexical"),
    ],
)
def test_ultra_identity_context_and_fallback(ctx, monkeypatch, understand_state, valid, actual):
    module = importlib.import_module("codesense.search")
    clock, calls = [0.0], []
    understood = planned_understanding()
    source = (
        'answer = eval_unit(QueryUnit("q", satisfiers='
        '(LexicalSatisfier(terms=(Term("alloc"),)),)), ctx)'
        if valid
        else 'answer = intent(1 / 0, "criterion", ctx)'
    )

    def understand(*args, **kwargs):
        calls.append("understand")
        clock[0] += 5
        if understand_state == "raises":
            raise RuntimeError("understanding unavailable")
        return understood if understand_state == "ok" else None

    def generate(*args, **kwargs):
        calls.append(("generate", kwargs.get("understanding")))
        clock[0] += 2
        return source

    monkeypatch.setattr(module.time, "perf_counter", lambda: clock[0])
    monkeypatch.setattr("codesense.llm.QueryUnderstanding.understand", understand)
    monkeypatch.setattr("codesense.llm.ScriptGenerator.generate", generate)
    monkeypatch.setattr(
        "codesense.llm.ScriptGenerator.repair",
        lambda *a, **k: pytest.fail("must not repair after execution"),
    )
    result = search("alloc", ctx, route="ultra-codegen", llm=object(), trace=False)
    assert result.route == actual and result.hits and result.script == source
    assert calls == ["understand", ("generate", understood if understand_state == "ok" else None)]
    assert result.understanding["elapsed"] == 5 and result.elapsed == 7
    assert result.understanding["status"] == ("completed" if understand_state == "ok" else "failed")
    if understand_state != "ok":
        assert result.understanding["error"]
        assert any("ultra-codegen" in note and "codegen" in note for note in result.notes)
    if not valid:
        assert result.supplementation is None


def test_ultra_without_llm_does_not_call_understanding_or_generation(ctx, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("no model call without LLM configuration")

    monkeypatch.setattr("codesense.llm.QueryUnderstanding.understand", unexpected)
    monkeypatch.setattr("codesense.llm.ScriptGenerator.generate", unexpected)
    result = search("alloc", ctx, route="ultra-codegen", trace=False)
    assert result.route == "lexical" and result.hits and result.understanding is None


@pytest.mark.parametrize(
    "target,expected", [(None, {"file"}), ((), {"method", "class"}), ("method", {"method"})]
)
@pytest.mark.parametrize("failure", ["none", "static", "runtime", "empty"])
def test_ultra_target_hint_survives_script_failure_and_caller_override(
    ctx,
    monkeypatch,
    target,
    expected,
    failure,
):
    # An explicit empty target must also suppress the query-text file heuristic.
    understood = planned_understanding(target="file")
    if target == ():
        understood = planned_understanding()
    source = {
        "none": 'answer = eval_unit(QueryUnit("q", satisfiers='
        '(LexicalSatisfier(terms=(Term("alloc"),)),)), ctx)',
        "static": 'answer = eval_unit("bad")',
        "runtime": 'answer = intent(1 / 0, "criterion", ctx)',
        "empty": 'answer = eval_unit(QueryUnit("none"), ctx)',
    }[failure]
    monkeypatch.setattr(
        "codesense.llm.QueryUnderstanding.understand", lambda *a, **kwargs: understood
    )
    monkeypatch.setattr("codesense.llm.ScriptGenerator.generate", lambda *a, **k: source)
    result = search(
        "Find files containing alloc",
        ctx,
        route="ultra-codegen",
        target=target,
        llm=object(),
        max_codegen_repairs=0,
        trace=False,
    )
    assert result.hits and {hit.kind for hit in result.hits} == expected
    assert result.route == ("ultra-codegen" if failure == "none" else "lexical")
    assert result.understanding["result"]["targets"] == (["file"] if target != () else [])
    assert result.script == source


def test_ultra_static_repair_keeps_same_understanding(ctx, monkeypatch):
    understood, calls = planned_understanding(), []
    invalid = 'answer = eval_unit(QueryUnit("q", satisfiers=LexicalSatisfier(terms=Term("alloc"))))'

    def generate(*args, **kwargs):
        calls.append(kwargs["understanding"])
        return invalid

    def repair(self, query, project, script, diagnostic, **kwargs):
        calls.append(kwargs["understanding"])
        assert "ctx" in diagnostic and 'terms=(Term("alloc"),)' in script
        return script[:-1] + ", ctx)"

    monkeypatch.setattr(
        "codesense.llm.QueryUnderstanding.understand", lambda *a, **kwargs: understood
    )
    monkeypatch.setattr("codesense.llm.ScriptGenerator.generate", generate)
    monkeypatch.setattr("codesense.llm.ScriptGenerator.repair", repair)
    result = search("alloc", ctx, route="ultra-codegen", llm=object(), trace=False)
    assert result.route == "ultra-codegen" and result.hits
    assert calls == [understood, understood]
    assert any("attempts=2" in note for note in result.notes)


def test_project_exposes_ultra_without_changing_plain_codegen(monkeypatch):
    from codesense import Project

    calls = []

    def understand(*args, **kwargs):
        calls.append("understand")
        return planned_understanding()

    monkeypatch.setattr("codesense.llm.QueryUnderstanding.understand", understand)
    monkeypatch.setattr(
        "codesense.llm.ScriptGenerator.generate",
        lambda *a, **k: (
            'answer = eval_unit(QueryUnit("q", satisfiers='
            '(LexicalSatisfier(terms=(Term("alloc"),)),)), ctx)'
        ),
    )
    project = Project(make_searchable_index(), llm=object())
    plain = project.search("alloc", trace=False)
    assert plain.route == "codegen" and plain.understanding is None and calls == []
    ultra = project.search("alloc", route="ultra-codegen", trace=False)
    assert ultra.route == "ultra-codegen" and ultra.hits and calls == ["understand"]


class TestRouting:
    def test_planned_schema_repair_is_not_a_public_search_parameter(self) -> None:
        assert "max_planned_repairs" not in inspect.signature(search).parameters

    def test_search_reports_key_stages_by_default(self, ctx, capsys) -> None:  # type: ignore[no-untyped-def]
        result = search("Find Java files containing alloc", ctx, route="lexical")

        output = capsys.readouterr().out
        assert result.hits
        assert "[codesense.search] search.start" in output
        assert "[codesense.search] route.start route='lexical'" in output
        assert "[codesense.search] lexical.terms" in output
        assert "[codesense.search] operator.start name='eval_unit'" in output
        assert "[codesense.search] operator.start name='top'" in output
        assert "[codesense.search] operator.start name='reach'" in output
        assert "[codesense.search] operator.start name='project'" in output
        assert "[codesense.search] target.enforce.done" in output
        assert "[codesense.search] search.done route='lexical'" in output

    def test_search_stage_reporting_can_be_disabled(self, ctx, capsys) -> None:  # type: ignore[no-untyped-def]
        result = search("alloc", ctx, route="lexical", trace=False)

        assert result.hits
        assert capsys.readouterr().out == ""

    def test_planned_search_reports_every_execution_step(
        self, ctx, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            "codesense.llm.QueryUnderstanding.understand",
            lambda *args, **kwargs: planned_understanding(),
        )

        result = search(
            "alloc",
            ctx,
            route="planned",
            llm=object(),
            vocabulary=(("alloc", 2),),
        )

        output = capsys.readouterr().out
        assert result.hits
        assert "[codesense.search] planned.understand.start" in output
        assert "[codesense.search] planned.plan.ready" in output
        assert "[codesense.search] operator.start step=" in output
        assert "[codesense.search] operator.done step=" in output
        assert "predicted=" in output
        assert "actual=" in output

    def test_codegen_search_reports_generation_execution_and_operators(
        self, ctx, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:  # type: ignore[no-untyped-def]
        source = (
            'unit = QueryUnit("q", satisfiers='
            '(LexicalSatisfier(terms=(Term("alloc"),)),))\n'
            "answer = top(eval_unit(unit, ctx), 10)\n"
        )
        monkeypatch.setattr(
            "codesense.llm.ScriptGenerator.generate",
            lambda *args, **kwargs: source,
        )

        result = search("alloc", ctx, route="codegen", llm=object())

        output = capsys.readouterr().out
        assert result.hits
        assert "[codesense.search] codegen.generate.start" in output
        assert "[codesense.search] codegen.generate.done" in output
        assert "[codesense.search] codegen.execute.start" in output
        assert "[codesense.search] operator.start name='eval_unit'" in output
        assert "[codesense.search] operator.done name='top'" in output
        assert "[codesense.search] codegen.execute.done" in output

    def test_codegen_normalizes_direct_singleton_tuple_contracts_before_validation(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        source = (
            'unit = QueryUnit("q", satisfiers=LexicalSatisfier(terms=Term("alloc")))\n'
            "answer = top(eval_unit(unit, ctx), 10)\n"
        )
        monkeypatch.setattr(
            "codesense.llm.ScriptGenerator.generate",
            lambda *args, **kwargs: source,
        )

        result = search("alloc", ctx, route="codegen", llm=object(), trace=False)

        assert result.route == "codegen"
        assert result.hits
        assert 'satisfiers=(LexicalSatisfier(terms=(Term("alloc"),)),)' in result.script

    def test_codegen_script_runs_real_intent_when_judging_is_enabled(
        self, ctx, monkeypatch: pytest.MonkeyPatch, codegen_route
    ) -> None:  # type: ignore[no-untyped-def]
        judge = CountingJudge()
        ctx = replace(ctx, judge=judge)
        source = (
            'unit = QueryUnit("q", satisfiers='
            '(LexicalSatisfier(terms=(Term("alloc"),)),))\n'
            'answer = intent(eval_unit(unit, ctx), "script criterion", ctx, max_items=60)\n'
        )
        monkeypatch.setattr(
            "codesense.llm.ScriptGenerator.generate",
            lambda *args, **kwargs: source,
        )

        result = search("alloc", ctx, route=codegen_route, llm=object(), judge=True)

        assert result.hits
        assert judge.concepts == ["script criterion"]

    def test_codegen_repairs_invalid_signature_before_execution(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        invalid = (
            'unit = QueryUnit("q", satisfiers=(LexicalSatisfier(terms=(Term("alloc"),)),))\n'
            "answer = eval_unit(unit)"
        )
        repaired = invalid.replace("eval_unit(unit)", "eval_unit(unit, ctx)")
        repairs: list[tuple[str, str]] = []
        monkeypatch.setattr("codesense.llm.ScriptGenerator.generate", lambda *a, **k: invalid)

        def repair(self, query, project, script, diagnostic, **kwargs):  # type: ignore[no-untyped-def]
            repairs.append((script, diagnostic))
            return repaired

        monkeypatch.setattr("codesense.llm.ScriptGenerator.repair", repair)

        result = search("alloc", ctx, route="codegen", llm=object(), trace=False)

        assert result.route == "codegen"
        assert result.hits
        assert result.script == repaired
        assert any("attempts=2" in note for note in result.notes)
        assert repairs[0][0] == invalid
        assert "line 2" in repairs[0][1] and "ctx" in repairs[0][1]

    def test_codegen_exhausted_validation_retries_fall_back_with_reason(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        invalid = "answer = eval_unit('x')"
        monkeypatch.setattr("codesense.llm.ScriptGenerator.generate", lambda *a, **k: invalid)
        monkeypatch.setattr("codesense.llm.ScriptGenerator.repair", lambda *a, **k: invalid)

        result = search("alloc", ctx, route="codegen", llm=object(), trace=False)

        assert result.route == "lexical"
        assert result.script == invalid
        assert any("attempts=2" in note and "ctx" in note for note in result.notes)

    def test_codegen_zero_repair_budget_does_not_request_repair(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            "codesense.llm.ScriptGenerator.generate", lambda *a, **k: "answer = eval_unit('x')"
        )

        def unexpected_repair(*args, **kwargs):  # type: ignore[no-untyped-def]
            pytest.fail("repair must not be called")

        monkeypatch.setattr("codesense.llm.ScriptGenerator.repair", unexpected_repair)
        result = search(
            "alloc", ctx, route="codegen", llm=object(), max_codegen_repairs=0, trace=False
        )

        assert result.route == "lexical"
        assert any("attempts=1" in note for note in result.notes)

    def test_codegen_repair_exception_records_attempt_count(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            "codesense.llm.ScriptGenerator.generate", lambda *a, **k: "answer = eval_unit('x')"
        )

        def fail_repair(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("repair endpoint unavailable")

        monkeypatch.setattr("codesense.llm.ScriptGenerator.repair", fail_repair)

        result = search("alloc", ctx, route="codegen", llm=object(), trace=False)

        assert result.route == "lexical"
        assert any(
            "attempts=2" in note and "repair endpoint unavailable" in note for note in result.notes
        )

    def test_codegen_execution_failure_does_not_trigger_repair(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        source = "answer = intent(1 / 0, 'criterion', ctx)"
        monkeypatch.setattr(
            "codesense.llm.ScriptGenerator.generate",
            lambda *a, **k: source,
        )

        def unexpected_repair(*args, **kwargs):  # type: ignore[no-untyped-def]
            pytest.fail("execution failure must not trigger repair")

        monkeypatch.setattr("codesense.llm.ScriptGenerator.repair", unexpected_repair)
        result = search("alloc", ctx, route="codegen", llm=object(), trace=False)

        assert result.route == "lexical"
        assert result.script == source
        assert any("attempts=1" in note and "ZeroDivisionError" in note for note in result.notes)

    def test_codegen_empty_frag_falls_back_to_lexical_and_preserves_script(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        source = 'answer = eval_unit(QueryUnit("none"), ctx)'
        monkeypatch.setattr("codesense.llm.ScriptGenerator.generate", lambda *a, **k: source)

        result = search("alloc", ctx, route="codegen", llm=object(), trace=False)

        assert result.route == "lexical"
        assert result.hits
        assert result.script == source
        assert any("empty Frag" in note for note in result.notes)

    def test_codegen_empty_frag_fallback_preserves_file_target(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        source = 'answer = eval_unit(QueryUnit("none"), ctx)'
        monkeypatch.setattr("codesense.llm.ScriptGenerator.generate", lambda *a, **k: source)

        result = search(
            "Find Java files containing alloc",
            ctx,
            route="codegen",
            llm=object(),
            trace=False,
        )

        assert result.route == "lexical"
        assert result.target == ("file",)
        assert result.hits
        assert {hit.kind for hit in result.hits} == {"file"}
        assert result.script == source

    def test_codegen_validates_real_intent_signature_even_when_judging_disabled(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            "codesense.llm.ScriptGenerator.generate",
            lambda *a, **k: "answer = intent(1, 'criterion')",
        )

        result = search(
            "alloc", ctx, route="codegen", llm=object(), max_codegen_repairs=0, trace=False
        )

        assert result.route == "lexical"
        assert any("intent()" in note and "ctx" in note for note in result.notes)

    def test_codegen_validation_failure_never_calls_earlier_intent(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        judge = CountingJudge()
        ctx = replace(ctx, judge=judge)
        script = (
            'unit = QueryUnit("q", satisfiers=(LexicalSatisfier(terms=(Term("alloc"),)),))\n'
            'judged = intent(eval_unit(unit, ctx), "criterion", ctx)\n'
            "answer = eval_unit(unit)"
        )
        monkeypatch.setattr("codesense.llm.ScriptGenerator.generate", lambda *a, **k: script)

        result = search(
            "alloc",
            ctx,
            route="codegen",
            llm=object(),
            judge=True,
            max_codegen_repairs=0,
            trace=False,
        )

        assert result.route == "lexical"
        assert judge.concepts == []


class TestIntentFallback:
    @staticmethod
    def _search(
        monkeypatch: pytest.MonkeyPatch,
        scores: Sequence[float],
        judge: CountingJudge,
        *,
        limit: int,
    ) -> SearchResult:
        ctx = replace(make_file_target_context(()), judge=judge)
        frag = scored_frag(ctx, scores)
        search_module = importlib.import_module("codesense.search")
        monkeypatch.setattr(
            search_module,
            "_planned",
            lambda *args, **kwargs: (frag, "", [], ()),
        )
        return search(
            "find allocation implementations",
            ctx,
            route="planned",
            llm=object(),
            judge=True,
            limit=limit,
        )

    def test_skips_fallback_when_candidate_count_is_not_over_threshold(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        judge = CountingJudge()

        result = self._search(monkeypatch, [0.0] * 20, judge, limit=20)

        assert len(result.hits) == 20
        assert judge.items == []

    def test_skips_fallback_when_tail_scores_are_still_strong(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        judge = CountingJudge()

        result = self._search(monkeypatch, [1.0] * 21, judge, limit=21)

        assert len(result.hits) == 21
        assert judge.items == []

    def test_runs_fallback_when_return_window_has_a_low_score_tail(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        judge = CountingJudge()
        scores = [1.0, *([0.5] * 15), *([0.1] * 5)]

        result = self._search(monkeypatch, scores, judge, limit=21)

        assert len(result.hits) == 21
        assert len(judge.items) == 21
        assert any("low-score tail" in note for note in result.notes)

    def test_fallback_preserves_candidates_outside_the_judging_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        judge = CountingJudge()
        scores = [1.0, *([0.5] * 64), *([0.1] * 5)]

        result = self._search(monkeypatch, scores, judge, limit=70)

        assert len(result.hits) == 70
        assert len(judge.items) == 60

    def test_reuses_identical_script_judgements_in_the_public_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        judge = CountingJudge()
        ctx = replace(make_file_target_context(()), judge=judge)
        scores = [1.0, *([0.5] * 15), *([0.1] * 5)]
        frag = scored_frag(ctx, scores)
        search_module = importlib.import_module("codesense.search")

        def route(query, route_ctx, *args, **kwargs):  # type: ignore[no-untyped-def]
            return intent(frag, query, route_ctx, max_items=60), "", [], ()

        monkeypatch.setattr(search_module, "_codegen", route)

        result = search(
            "find allocation implementations",
            ctx,
            route="codegen",
            llm=object(),
            judge=True,
            limit=20,
        )

        assert len(result.hits) == 20
        assert len(judge.items) == 21

    def test_rejects_an_unknown_route(self, ctx) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(ValueError, match="route must be one of"):
            search("x", ctx, route="telepathy")

    def test_without_an_llm_it_falls_back_to_lexical(self, ctx) -> None:  # type: ignore[no-untyped-def]
        """A search that works without a key is worth more than one that
        refuses."""
        assert search("alloc", ctx, route="codegen").route == "lexical"

    def test_a_failing_route_degrades_rather_than_raising(self, ctx) -> None:  # type: ignore[no-untyped-def]
        result = search("alloc", ctx, route="codegen", llm=Exploding())
        assert result.route == "lexical"
        assert any("fell back" in note for note in result.notes)

    def test_every_route_is_reachable(self) -> None:
        assert set(ROUTES) == {"codegen", "planned", "lexical", "ultra-codegen"}

    def test_planned_route_executes_the_validated_spec(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            "codesense.llm.QueryUnderstanding.understand",
            lambda *args, **kwargs: planned_understanding(),
        )

        result = search(
            "alloc",
            ctx,
            route="planned",
            llm=object(),
            vocabulary=(("alloc", 2),),
        )

        assert result.route == "planned"
        assert result.hits

    def test_planned_target_is_used_when_the_caller_did_not_supply_one(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            "codesense.llm.QueryUnderstanding.understand",
            lambda *args, **kwargs: planned_understanding(target=("file",)),
        )

        result = search(
            "alloc",
            ctx,
            route="planned",
            llm=object(),
            vocabulary=(("alloc", 2),),
        )

        assert result.route == "planned"
        assert result.target == ("file",)
        assert {hit.kind for hit in result.hits} == {"file"}

    def test_planned_empty_target_suppresses_query_text_inference(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            "codesense.llm.QueryUnderstanding.understand",
            lambda *args, **kwargs: planned_understanding(),
        )

        result = search(
            "Find Java files containing alloc",
            ctx,
            route="planned",
            llm=object(),
            vocabulary=(("alloc", 2),),
        )

        assert result.route == "planned"
        assert result.target == ()
        assert {hit.kind for hit in result.hits} == {"class", "method"}

    def test_explicit_empty_target_overrides_the_planned_target(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            "codesense.llm.QueryUnderstanding.understand",
            lambda *args, **kwargs: planned_understanding(target=("file",)),
        )

        result = search(
            "alloc",
            ctx,
            route="planned",
            llm=object(),
            vocabulary=(("alloc", 2),),
            target=(),
        )

        assert result.route == "planned"
        assert result.target == ()
        assert {hit.kind for hit in result.hits} == {"class", "method"}

    def test_structured_empty_target_suppresses_query_text_inference(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            "codesense.llm.QueryUnderstanding.understand",
            lambda *args, **kwargs: planned_understanding(target=()),
        )

        result = search(
            "Find Java files containing alloc",
            ctx,
            route="planned",
            llm=object(),
            vocabulary=(("alloc", 2),),
        )

        assert result.route == "planned"
        assert result.target == ()
        assert {hit.kind for hit in result.hits} == {"class", "method"}

    @pytest.mark.parametrize("failure_point", ["build_spec", "plan"])
    def test_planned_file_target_survives_a_downstream_failure(
        self,
        ctx,
        monkeypatch: pytest.MonkeyPatch,
        failure_point: str,
    ) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            "codesense.llm.QueryUnderstanding.understand",
            lambda *args, **kwargs: planned_understanding(target=("file",)),
        )

        def fail(*args: object, **kwargs: object) -> None:
            raise RuntimeError(f"forced {failure_point} failure")

        monkeypatch.setattr(f"codesense.ql.compile.{failure_point}", fail)

        result = search(
            "alloc",
            ctx,
            route="planned",
            llm=object(),
            vocabulary=(("alloc", 2),),
        )

        assert result.route == "lexical"
        assert result.target == ("file",)
        assert {hit.kind for hit in result.hits} == {"file"}
        assert any(f"RuntimeError: forced {failure_point} failure" in note for note in result.notes)

    def test_planned_empty_target_survives_failure_and_suppresses_inference(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            "codesense.llm.QueryUnderstanding.understand",
            lambda *args, **kwargs: planned_understanding(target=()),
        )

        def fail(*args: object, **kwargs: object) -> None:
            raise RuntimeError("forced plan failure")

        monkeypatch.setattr("codesense.ql.compile.plan", fail)

        result = search(
            "Find Java files containing alloc",
            ctx,
            route="planned",
            llm=object(),
            vocabulary=(("alloc", 2),),
        )

        assert result.route == "lexical"
        assert result.target == ()
        assert {hit.kind for hit in result.hits} == {"class", "method"}
        assert any("RuntimeError: forced plan failure" in note for note in result.notes)

    @pytest.mark.parametrize("explicit_target", [(), "unsupported"])
    def test_explicit_empty_target_overrides_planned_target_during_fallback(
        self,
        ctx,
        monkeypatch: pytest.MonkeyPatch,
        explicit_target: object,
    ) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            "codesense.llm.QueryUnderstanding.understand",
            lambda *args, **kwargs: planned_understanding(target=("file",)),
        )

        def fail(*args: object, **kwargs: object) -> None:
            raise RuntimeError("forced build failure")

        monkeypatch.setattr("codesense.ql.compile.build_spec", fail)

        result = search(
            "find Java files containing alloc",
            ctx,
            route="planned",
            llm=object(),
            vocabulary=(("alloc", 2),),
            target=explicit_target,  # type: ignore[arg-type]
        )

        assert result.route == "lexical"
        assert result.target == ()
        assert {hit.kind for hit in result.hits} == {"class", "method"}

    @pytest.mark.parametrize("judge_enabled", [False, True])
    def test_planned_judging_obeys_the_public_flag_and_precedes_file_projection(
        self,
        monkeypatch: pytest.MonkeyPatch,
        judge_enabled: bool,
    ) -> None:
        judge = CountingJudge()
        ctx = make_searchable_index().to_context(judge=judge)
        monkeypatch.setattr(
            "codesense.llm.QueryUnderstanding.understand",
            lambda *args, **kwargs: planned_understanding(
                target=("file",), concept="declarations that allocate buffers"
            ),
        )

        result = search(
            "alloc",
            ctx,
            route="planned",
            llm=object(),
            vocabulary=(("alloc", 2),),
            judge=judge_enabled,
        )

        assert result.route == "planned"
        assert result.target == ("file",)
        if judge_enabled:
            assert [item.symbol_id for item in judge.items] == [1, 2]
            assert {item.kind for item in judge.items} == {"class", "method"}
        else:
            assert judge.items == []

    def test_planned_late_failure_does_not_judge_fallback_twice(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        judge = CountingJudge()
        ctx = make_searchable_index().to_context(judge=judge)
        monkeypatch.setattr(
            "codesense.llm.QueryUnderstanding.understand",
            lambda *args, **kwargs: planned_understanding(
                target=("file",), concept="declarations that allocate buffers"
            ),
        )
        plan_module = importlib.import_module("codesense.ql.compile.plan")

        def fail(*args: object, **kwargs: object) -> None:
            raise RuntimeError("forced projection failure")

        monkeypatch.setattr(plan_module.ProjectTarget, "apply", fail)

        result = search(
            "alloc",
            ctx,
            route="planned",
            llm=object(),
            vocabulary=(("alloc", 2),),
            judge=True,
        )

        assert result.route == "lexical"
        assert result.target == ("file",)
        assert {hit.kind for hit in result.hits} == {"file"}
        assert [item.symbol_id for item in judge.items] == [1, 2]


class TestLexicalRoute:
    def test_matches_the_querys_own_words(self, ctx) -> None:  # type: ignore[no-untyped-def]
        """Both carry `alloc` in their name, so they tie and the tie breaks on
        ascending symbol id -- which is what makes a result reproducible."""
        assert [h.name for h in search("alloc", ctx, route="lexical")] == [
            "PooledAllocator",
            "allocBuf",
        ]

    def test_reaches_a_project_spelling_through_grounding(self) -> None:
        """The query says `buffer`; the project writes `buf`. Closing that gap
        is what the expansion table is for."""
        index = make_searchable_index()
        index.expansion = {"buffer": [("buf", 0.75, "prefix")]}
        result = search("buffer", index.to_context(), route="lexical")
        assert "allocBuf" in [h.name for h in result]

    def test_drops_stopwords(self, ctx) -> None:  # type: ignore[no-untyped-def]
        """`and` is a real Java identifier, so ICF alone will not push it far
        enough down."""
        assert "and" not in search("alloc and buf", ctx, route="lexical").notes[0]

    def test_a_query_with_no_usable_word_says_so(self, ctx) -> None:  # type: ignore[no-untyped-def]
        result = search("quantum entanglement", ctx, route="lexical")
        assert not result.hits
        assert "vocabulary" in result.notes[0]

    def test_honours_the_limit(self, ctx) -> None:  # type: ignore[no-untyped-def]
        assert len(search("alloc", ctx, route="lexical", limit=1)) == 1

    def test_is_reproducible(self, ctx) -> None:  # type: ignore[no-untyped-def]
        first = [h.symbol_id for h in search("alloc", ctx, route="lexical")]
        assert first == [h.symbol_id for h in search("alloc", ctx, route="lexical")]


class TestResultTarget:
    def test_explicit_file_target_returns_only_files(self, ctx) -> None:  # type: ignore[no-untyped-def]
        result = search("alloc", ctx, route="lexical", target="file")

        assert result.target == ("file",)
        assert {hit.kind for hit in result.hits} == {"file"}
        assert [hit.file for hit in result.hits] == ["a/Pooled.java"]

    def test_mixed_function_and_file_target_adds_owner_files(self) -> None:
        ctx = make_file_target_context((0,))

        result = search("alloc", ctx, route="lexical", target=("function", "file"))

        assert result.target == ("function", "method", "constructor", "file")
        assert {hit.kind for hit in result.hits} == {"method", "file"}

    @pytest.mark.parametrize(
        "query",
        [
            "Find Java files containing alloc references",
            "Find Python files containing alloc references",
            "List source files with alloc",
            "Show files matching alloc",
            "Return a file for alloc",
            "Which files contain alloc",
            "列出 Java 文件中包含 alloc 的项",
            "哪些文件包含 alloc",
        ],
    )
    def test_clear_output_requests_infer_the_file_target(self, ctx, query: str) -> None:  # type: ignore[no-untyped-def]
        result = search(query, ctx, route="lexical")

        assert result.target == ("file",)
        assert {hit.kind for hit in result.hits} == {"file"}

    @pytest.mark.parametrize(
        "query",
        [
            "find methods that write a file using alloc",
            "find methods that write files using alloc",
            "find methods that process python files using alloc",
            "find methods that return a file using alloc",
            "find methods that list files using alloc",
            "find file-writing methods using alloc",
            "find file handlers using alloc",
            "查找返回文件的 alloc 方法",
            "查找文件处理 alloc 方法",
        ],
    )
    def test_file_in_object_position_does_not_infer_a_file_target(self, ctx, query: str) -> None:  # type: ignore[no-untyped-def]
        result = search(query, ctx, route="lexical")

        assert result.target == ()
        assert {hit.kind for hit in result.hits} == {"class", "method"}

    @pytest.mark.parametrize("query", ["alloc import", "alloc reference", "alloc references"])
    def test_relation_words_do_not_infer_a_file_target(self, ctx, query: str) -> None:  # type: ignore[no-untyped-def]
        result = search(query, ctx, route="lexical")

        assert result.target == ()
        assert all(hit.kind != "file" for hit in result.hits)

    def test_explicit_target_wins_over_query_inference(self, ctx) -> None:  # type: ignore[no-untyped-def]
        result = search("alloc files", ctx, route="lexical", target="unknown")

        assert result.target == ()
        assert {hit.kind for hit in result.hits} == {"class", "method"}

    def test_default_search_never_leaks_file_nodes(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        file_frag = Frag(nodes=ctx.symbols.get_many((3,)))
        search_module = importlib.import_module("codesense.search")
        monkeypatch.setattr(
            search_module,
            "_codegen",
            lambda *args, **kwargs: (file_frag, "", [], ()),
        )

        result = search("alloc", ctx, route="codegen", llm=object())

        assert result.target == ()
        assert all(hit.kind != "file" for hit in result.hits)
        assert result.supplementation.primary_hits == ()

    def test_fallback_preserves_file_target(self, ctx) -> None:  # type: ignore[no-untyped-def]
        result = search("find files containing alloc", ctx, route="codegen", llm=Exploding())

        assert result.route == "lexical"
        assert result.target == ("file",)
        assert {hit.kind for hit in result.hits} == {"file"}
        assert any("lexical approximation" in note for note in result.notes)

    def test_codegen_returned_files_override_object_position_text(
        self, ctx, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        source = (
            'unit = QueryUnit("q", satisfiers=(LexicalSatisfier(terms=(Term("alloc"),)),))\n'
            'answer = project(eval_unit(unit, ctx), ctx, edge="in_file", '
            'kind=("file",), include_self=True)\n'
        )
        monkeypatch.setattr(
            "codesense.llm.ScriptGenerator.generate",
            lambda *args, **kwargs: source,
        )

        result = search(
            "find methods that write a file using alloc",
            ctx,
            route="codegen",
            llm=object(),
        )

        assert result.target == ("file",)
        assert [hit.kind for hit in result.hits] == ["file"]

    def test_public_limit_above_one_hundred_reaches_the_planned_spec(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctx = make_file_target_context(tuple(range(120)))
        monkeypatch.setattr(
            "codesense.llm.QueryUnderstanding.understand",
            lambda *args, **kwargs: planned_understanding(target=("file",)),
        )

        result = search(
            "alloc",
            ctx,
            route="planned",
            llm=object(),
            vocabulary=(("alloc", 120),),
            limit=120,
        )

        assert len(result.hits) == 120
        assert "[:120]" in result.script

    def test_small_public_limit_is_applied_after_file_aggregation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctx = make_file_target_context((0, 0, 1))
        monkeypatch.setattr(
            "codesense.llm.QueryUnderstanding.understand",
            lambda *args, **kwargs: planned_understanding(target=("file",)),
        )

        result = search(
            "alloc",
            ctx,
            route="planned",
            llm=object(),
            vocabulary=(("alloc", 3),),
            limit=2,
        )

        assert [hit.file for hit in result.hits] == ["src/F0.java", "src/F1.java"]
        assert result.script.index("project(") < result.script.index("[:2]")


class TestStructuralCoherence:
    def test_boosts_existing_candidate_near_the_strongest_hit(self, ctx) -> None:  # type: ignore[no-untyped-def]
        def scored(value: float) -> Evidence:
            return Evidence(
                unit_hits=(
                    UnitHit(
                        unit="query",
                        signal=Evidence.COMBINED,
                        detail="query score",
                        score=value,
                    ),
                )
            )

        frag = Frag(
            nodes=ctx.symbols.get_many((1, 2, 3)),
            evidence={1: scored(0.9), 2: scored(0.7), 3: scored(0.8)},
        )

        result = _cohere(frag, ctx, seeds=1, boost=0.6)

        assert set(result.nodes) == {1, 2, 3}
        assert score_of(result, 1) == pytest.approx(0.9)
        assert score_of(result, 2) == pytest.approx(1.12)
        assert score_of(result, 3) == pytest.approx(0.8)
        ranked = _rank(result, 3)
        assert [hit.symbol_id for hit in ranked] == [2, 1, 3]
        assert ranked[0].score == pytest.approx(1.12)
        assert "calls/contains" in ranked[0].why
        assert "@graph" in ranked[0].why
        structural = [hit for hit in result.evidence_for(2).unit_hits if hit.signal == "structural"]
        assert len(structural) == 1
        assert structural[0].field == "graph"


class TestHits:
    def test_ranks_from_one(self, ctx) -> None:  # type: ignore[no-untyped-def]
        assert search("alloc", ctx, route="lexical").hits[0].rank == 1

    def test_carries_a_location(self, ctx) -> None:  # type: ignore[no-untyped-def]
        found = {h.name: h for h in search("alloc", ctx, route="lexical")}
        assert found["allocBuf"].file == "a/Pooled.java"
        assert found["allocBuf"].line == 20

    def test_explains_why_it_matched(self, ctx) -> None:  # type: ignore[no-untyped-def]
        """Without this a result is unfalsifiable."""
        assert "alloc" in search("alloc", ctx, route="lexical").hits[0].why

    def test_why_omits_the_summary_hit(self, ctx) -> None:  # type: ignore[no-untyped-def]
        """It repeats the unit total, which is already the score column."""
        assert "combined" not in search("alloc", ctx, route="lexical").hits[0].why

    def test_scores_descend(self, ctx) -> None:  # type: ignore[no-untyped-def]
        scores = [h.score for h in search("alloc pooled", ctx, route="lexical")]
        assert scores == sorted(scores, reverse=True)


class TestSearchResult:
    def test_reports_the_route_and_timing(self, ctx) -> None:  # type: ignore[no-untyped-def]
        text = search("alloc", ctx, route="lexical").explain()
        assert "lexical" in text and "hits in" in text

    def test_reports_the_effective_target(self, ctx) -> None:  # type: ignore[no-untyped-def]
        text = search("alloc", ctx, route="lexical", target="file").explain()
        assert "target: file" in text

    def test_explain_includes_the_script_when_there_is_one(self) -> None:
        """The artifact is the point: a result you cannot re-run is not much
        use."""
        result = SearchResult(query="q", script="answer = frag")
        assert "answer = frag" in result.explain()

    def test_iterates_over_hits(self) -> None:
        result = SearchResult(query="q", hits=[Hit(1, 2, "n", "method", "f.java", 3, 0.5)])
        assert [h.name for h in result] == ["n"]

    def test_len_counts_hits(self) -> None:
        assert len(SearchResult(query="q")) == 0

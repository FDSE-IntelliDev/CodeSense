"""Retrieval briefs normalize semantic proposals before deterministic probing."""

import json

import pytest
from pydantic import ValidationError

from tests.unit.llm.test_compiler import BrokenSession, SequencedSession, config


def test_brief_extractor_records_usage_across_schema_repair():
    from codesense.llm import RetrievalBriefExtractor
    from codesense.llm.usage import UsageTracker
    from tests.unit.llm.test_usage import UsageSession, usage_body

    tracker = UsageTracker()
    session = UsageSession(usage_body("{}"), usage_body(json.dumps(brief_payload())))
    result = RetrievalBriefExtractor(config(), session=session, usage_tracker=tracker).extract(
        "q", "p", ()
    )
    assert result is not None and tracker.calls == 2
    snapshot = tracker.snapshot().to_dict()
    assert snapshot["total_tokens"] == 24
    assert [stage["stage"] for stage in snapshot["stages"]] == ["brief", "brief_repair"]


def brief_payload():
    """A consumer query whose returned subject, not its anchor, is core."""
    return {
        "intent_kind": "find_callers_or_consumers",
        "concepts": [
            {
                "name": "consumers",
                "concept": "consumers of cache",
                "role": "core",
                "terms": [{"value": "cache", "source": "literal", "weight": 1.0}],
            }
        ],
        "relations": [],
        "targets": [],
        "criterion": "Consumes the cache",
    }


def test_retrieval_brief_response_format_uses_strict_json_schema():
    from codesense.llm.schema import retrieval_brief_response_format

    declaration = retrieval_brief_response_format()
    assert declaration["type"] == "json_schema"
    assert declaration["json_schema"]["strict"] is True
    assert declaration["json_schema"]["schema"]["additionalProperties"] is False


def test_retrieval_brief_normalizes_hyphen_and_space_phrases_but_preserves_identifiers():
    from codesense.llm.schema import RetrievalBrief

    payload = brief_payload()
    payload["concepts"][0]["terms"] = [
        {"value": t, "weight": w, "source": s}
        for t, w, s in [
            ("personal-name", 0.8, "literal"),
            ("subfield 6", 0.7, "literal"),
            ("PlayIterator", 1, "literal"),
            ("run_state", 0.9, "literal"),
            ("PERSONAL", 0.9, "derived"),
            ("personal", 0.9, "literal"),
        ]
    ]
    payload["concepts"].append({**payload["concepts"][0], "name": "background", "role": "context"})
    result = RetrievalBrief.model_validate(payload)
    terms = result.concepts[0].terms
    assert [t.value for t in terms] == ["personal", "name", "subfield", "PlayIterator", "run_state"]
    assert terms[0].weight == 0.9 and terms[0].source.value == "literal"
    assert result.concepts[1].terms  # shared terms survive across concepts


@pytest.mark.parametrize(
    "problem", ["no_core", "duplicate", "unknown", "self", "two_results", "empty"]
)
def test_retrieval_brief_requires_at_least_one_core_concept_and_valid_relations(problem):
    from codesense.llm.schema import RetrievalBrief

    payload = brief_payload()
    source = {"kind": "unit", "unit": "consumers"}
    target = {"kind": "result", "unit": None}
    if problem == "no_core":
        payload["concepts"][0]["role"] = "context"
    elif problem == "duplicate":
        payload["concepts"] *= 2
    elif problem == "empty":
        payload["concepts"][0]["terms"][0]["value"] = "a - 6"
    else:
        if problem == "unknown":
            source["unit"] = "missing"
        elif problem == "self":
            target = source.copy()
        elif problem == "two_results":
            source = target.copy()
        payload["relations"] = [{"source": source, "target": target, "edges": ["calls"]}]
    with pytest.raises(ValidationError):
        RetrievalBrief.model_validate(payload)


def test_retrieval_brief_allows_multiple_result_bound_relations():
    from codesense.llm.schema import QueryUnderstandingResult, RetrievalBrief

    payload = brief_payload()
    payload["intent_kind"] = "find_implementations"
    payload["concepts"] = [
        {
            "name": "worksheet_interface",
            "concept": "worksheet interface",
            "role": "context",
            "terms": [{"value": "Sheet", "source": "literal", "weight": 1.0}],
        },
        {
            "name": "worksheet_impl",
            "concept": "implementations of worksheet interface",
            "role": "core",
            "terms": [{"value": "worksheet", "source": "literal", "weight": 1.0}],
        },
        {
            "name": "file_reading",
            "concept": "file reading",
            "role": "context",
            "terms": [{"value": "ExcelReader", "source": "derived", "weight": 0.9}],
        },
    ]
    relations = [
        {
            "source": {"kind": "result", "unit": None},
            "target": {"kind": "unit", "unit": "worksheet_interface"},
            "edges": ["implements"],
        },
        {
            "source": {"kind": "unit", "unit": "file_reading"},
            "target": {"kind": "result", "unit": None},
            "edges": ["calls", "references"],
        },
    ]
    payload["relations"] = relations
    brief = RetrievalBrief.model_validate(payload)
    assert len(brief.relations) == 2

    # Planned's QueryUnderstandingResult must keep its single-result-relation guard.
    planned_payload = {
        "units": [
            {
                "name": c["name"],
                "concept": c["concept"],
                "query_terms": [c["terms"][0]["value"]],
                "terms": [
                    {**t, "related_query_terms": [t["value"]], "reason": "test"} for t in c["terms"]
                ],
            }
            for c in payload["concepts"]
        ],
        "relations": relations,
        "targets": [],
        "annotations": [],
        "criterion": payload["criterion"],
    }
    with pytest.raises(ValidationError, match="at most one result-bound relation"):
        QueryUnderstandingResult.model_validate(planned_payload)


def test_retrieval_brief_aligns_harmless_relation_endpoint_style_and_rejects_ambiguous_or_self():
    from codesense.llm.schema import RetrievalBrief

    payload = brief_payload()
    payload["concepts"] = [
        {
            "name": "worksheet_interface",
            "concept": "worksheet interface",
            "role": "context",
            "terms": [{"value": "Sheet", "source": "literal", "weight": 1.0}],
        },
        {
            "name": "file_reading",
            "concept": "file reading",
            "role": "core",
            "terms": [{"value": "ExcelReader", "source": "derived", "weight": 0.9}],
        },
    ]
    payload["relations"] = [
        {
            "source": {"kind": "unit", "unit": "File Reading"},
            "target": {"kind": "unit", "unit": "WorksheetInterface"},
            "edges": ["references"],
        },
        {
            "source": {"kind": "result", "unit": None},
            "target": {"kind": "unit", "unit": "worksheet-interface"},
            "edges": ["implements"],
        },
    ]
    brief = RetrievalBrief.model_validate(payload)
    assert brief.relations[0].source.unit == "file_reading"
    assert brief.relations[0].target.unit == "worksheet_interface"
    assert brief.relations[1].target.unit == "worksheet_interface"

    # Self-loop after alignment is still rejected.
    self_loop = {
        **payload,
        "relations": [
            {
                "source": {"kind": "unit", "unit": "file_reading"},
                "target": {"kind": "unit", "unit": "FileReading"},
                "edges": ["calls"],
            }
        ],
    }
    with pytest.raises(ValidationError, match="connect a unit to itself"):
        RetrievalBrief.model_validate(self_loop)

    # Ambiguous folded names must not guess; unknown names list declared concepts.
    ambiguous = {
        **payload,
        "concepts": [
            *payload["concepts"],
            {
                "name": "FileReading",
                "concept": "duplicate folded name",
                "role": "context",
                "terms": [{"value": "reader", "source": "literal", "weight": 0.8}],
            },
        ],
        "relations": [
            {
                "source": {"kind": "unit", "unit": "file-reading"},
                "target": {"kind": "result", "unit": None},
                "edges": ["calls"],
            }
        ],
    }
    with pytest.raises(ValidationError, match="known: worksheet_interface, file_reading"):
        RetrievalBrief.model_validate(ambiguous)


def test_brief_extractor_repairs_invalid_schema_once_and_degrades_on_failure():
    from codesense.llm.brief import RetrievalBriefExtractor

    good = brief_payload()
    bad = {**good, "concepts": []}
    messages = [{"content": json.dumps(x)} for x in (bad, good)]
    session = SequencedSession(messages)
    extractor = RetrievalBriefExtractor(config(), session)
    result = extractor.extract("consumers", "demo", ())
    assert result is not None and result.intent_kind.value == "find_callers_or_consumers"
    assert extractor.last_attempts == 2 and extractor.last_error is None
    assert len(extractor.last_repair_diagnostics) == 1
    assert "concepts" in extractor.last_repair_diagnostics[0]
    assert len(session.calls) == 2
    first, repair = [call["json"]["messages"][0]["content"] for call in session.calls]
    assert first in repair and messages[0]["content"] in repair
    assert "concepts" in repair and "Diagnostic:" in repair
    for failing in (SequencedSession([messages[0], messages[0]]), BrokenSession()):
        extractor = RetrievalBriefExtractor(config(), failing)
        assert extractor.extract("q", "demo", ()) is None
        assert extractor.last_attempts >= 1 and extractor.last_error


def test_brief_prompt_defines_core_relative_to_returned_answer():
    from codesense.llm.brief import RetrievalBriefExtractor

    session = SequencedSession([{"content": json.dumps(brief_payload())}])
    RetrievalBriefExtractor(config(), session).extract("consumers", "demo", [("cache", 10)])
    prompt = session.calls[0]["json"]["messages"][0]["content"]
    assert "callers/consumers are core" in prompt
    assert "Do not demote an explicitly requested subject to context" in prompt
    assert "dependency or\n  relation anchor is not automatically core" in prompt
    assert "unless the query also asks for the callee's own code" in prompt
    assert "atomic" in prompt and "Only request file targets" in prompt
    assert "Use an empty list [] for targets" in prompt
    assert "not from How/Where prefixes alone" in prompt
    assert "do not split intact words like subfield" in prompt
    assert "short unique snake_case key" in prompt
    assert "copy one of your declared concepts[].name keys verbatim" in prompt
    assert "Leave relations as []" in prompt
    assert "JSON schema:\n" not in prompt
    assert "cache:10" in prompt

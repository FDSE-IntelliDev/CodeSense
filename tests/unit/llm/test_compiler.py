"""Provider-boundary tests for structured query understanding."""

from __future__ import annotations

import json
import logging

import pytest

from codesense.llm.compiler import PROMPT, QueryUnderstanding
from codesense.llm.config import LlmConfig
from codesense.llm.schema import QueryUnderstandingResult, TargetKind


def valid_payload() -> dict[str, object]:
    return {
        "units": [
            {
                "name": "page_request",
                "concept": "the PageRequest type",
                "query_terms": ["PageRequest"],
                "terms": [
                    {
                        "value": "PageRequest",
                        "source": "literal",
                        "weight": 1.0,
                        "related_query_terms": ["PageRequest"],
                        "reason": "named by the query",
                    }
                ],
            }
        ],
        "relations": [
            {
                "source": {"kind": "result", "unit": None},
                "target": {"kind": "unit", "unit": "page_request"},
                "edges": ["references"],
            }
        ],
        "targets": ["file"],
        "annotations": [],
        "criterion": "A file whose code references PageRequest",
    }


class FakeResponse:
    def __init__(self, message: dict[str, object], *, error: Exception | None = None) -> None:
        self._message = message
        self._error = error

    def raise_for_status(self) -> None:
        if self._error is not None:
            raise self._error

    def json(self) -> dict[str, object]:
        return {"choices": [{"message": self._message}]}


class FakeSession:
    def __init__(self, message: dict[str, object], *, error: Exception | None = None) -> None:
        self.response = FakeResponse(message, error=error)
        self.calls: list[dict[str, object]] = []

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append({"url": url, **kwargs})
        return self.response


class SequencedSession:
    def __init__(self, messages: list[dict[str, object]]) -> None:
        self._messages = iter(messages)
        self.calls: list[dict[str, object]] = []

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append({"url": url, **kwargs})
        return FakeResponse(next(self._messages))


class BrokenSession:
    def post(self, _url: str, **_kwargs: object) -> FakeResponse:
        raise ConnectionError("network unavailable")


def config() -> LlmConfig:
    return LlmConfig(api_key="test", base_url="https://example.invalid/v1", model="model")


def test_prompt_describes_semantic_sources_result_roles_and_json_output() -> None:
    prompt = " ".join(PROMPT.lower().split())

    assert all(source in prompt for source in ("literal", "synonym", "derived"))
    assert all(edge in prompt for edge in ("calls", "contains", "references", "imports", "in_file"))
    assert "result endpoint" in prompt
    assert "outside this sample" in prompt
    assert "json" in prompt


def test_prompt_documents_hierarchy_relations_and_direction() -> None:
    prompt = " ".join(PROMPT.lower().split())

    assert all(edge in prompt for edge in ("extends", "implements", "overrides"))
    assert "concrete" in prompt
    assert "abstract" in prompt


def test_prompt_restricts_file_and_callable_targets_to_explicit_object_requests() -> None:
    prompt = " ".join(PROMPT.split())
    assert "Only request file targets when the query asks for files themselves" in prompt
    assert "Do not infer function/method targets merely because a behavior" in prompt
    assert "definition locations, module ownership or cross-component consumers" in prompt
    assert "keep targets []" in prompt


def test_understanding_posts_schema_and_returns_a_typed_model() -> None:
    session = FakeSession({"content": json.dumps(valid_payload())})

    understood = QueryUnderstanding(config(), session=session).understand(
        "Find files whose code references PageRequest",
        "demo",
        (("page", 20), ("request", 8)),
    )

    assert isinstance(understood, QueryUnderstandingResult)
    assert understood.targets == [TargetKind.FILE]
    call = session.calls[0]
    assert call["url"] == "https://example.invalid/v1/chat/completions"
    body = call["json"]
    assert body["response_format"]["type"] == "json_schema"  # type: ignore[index]
    assert body["response_format"]["json_schema"]["strict"] is True  # type: ignore[index]
    assert "page:20" in body["messages"][0]["content"]  # type: ignore[index]
    assert body["temperature"] == 0  # type: ignore[index]


@pytest.mark.parametrize(
    "message",
    [
        {"refusal": "cannot comply", "content": None},
        {},
        {"content": "not json"},
        {"content": json.dumps({"units": []})},
    ],
)
def test_unusable_provider_messages_return_none(message: dict[str, object]) -> None:
    session = FakeSession(message)

    assert QueryUnderstanding(config(), session=session).understand("query", "demo", ()) is None


def test_schema_validation_warning_identifies_invalid_field_paths(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = FakeSession(
        {
            "content": json.dumps(
                {
                    "semantic_units": [],
                    "criterion": "Return matching files",
                }
            )
        }
    )

    with caplog.at_level(logging.WARNING, logger="codesense.llm.compiler"):
        understood = QueryUnderstanding(config(), session=session).understand("query", "demo", ())

    assert understood is None
    warning = caplog.records[-1].getMessage()
    assert "units: Field required" in warning
    assert "semantic_units: Extra inputs are not permitted" in warning


def test_schema_failure_is_retried_with_the_original_prompt_diagnostic_and_response() -> None:
    invalid = valid_payload()
    invalid["relations"] = [
        {
            "source": {"kind": "unit", "unit": "page_request"},
            "target": {"kind": "unit", "unit": "page_request"},
            "edges": ["references"],
        }
    ]
    previous_response = json.dumps(invalid)
    session = SequencedSession(
        [
            {"content": previous_response},
            {"content": json.dumps(valid_payload())},
        ]
    )

    understood = QueryUnderstanding(config(), session=session).understand(
        "Find files whose code references PageRequest",
        "demo",
        (("page", 20),),
    )

    assert isinstance(understood, QueryUnderstandingResult)
    assert len(session.calls) == 2
    original_prompt = PROMPT.format(
        project="demo",
        query="Find files whose code references PageRequest",
        vocab="page:20",
    )
    assert session.calls[1]["json"]["messages"][0]["content"] == (  # type: ignore[index]
        f"{original_prompt}\n"
        "The previous structured query failed schema validation.\n\n"
        "Diagnostic:\n"
        "<root>: Value error, a relation cannot connect a unit to itself\n\n"
        "Previous response:\n"
        f"{previous_response}\n\n"
        "Return a complete corrected JSON object matching the original schema.\n"
    )
    assert (
        session.calls[1]["json"]["response_format"]
        == (  # type: ignore[index]
            session.calls[0]["json"]["response_format"]  # type: ignore[index]
        )
    )


def test_schema_repair_stops_after_the_configured_attempt_count() -> None:
    invalid = valid_payload()
    invalid["relations"] = [
        {
            "source": {"kind": "unit", "unit": "page_request"},
            "target": {"kind": "unit", "unit": "page_request"},
            "edges": ["references"],
        }
    ]
    message = {"content": json.dumps(invalid)}
    session = SequencedSession([message, message])

    understood = QueryUnderstanding(config(), session=session, max_repairs=1).understand(
        "query", "demo", ()
    )

    assert understood is None
    assert len(session.calls) == 2


def test_http_failure_returns_none() -> None:
    session = FakeSession({"content": "unused"}, error=RuntimeError("bad gateway"))

    assert QueryUnderstanding(config(), session=session).understand("query", "demo", ()) is None


def test_transport_failure_returns_none() -> None:
    assert (
        QueryUnderstanding(config(), session=BrokenSession()).understand("query", "demo", ())
        is None
    )


def test_complete_message_shape_is_consumed_without_loose_brace_extraction() -> None:
    content = f"prefix {json.dumps(valid_payload())} suffix"
    session = FakeSession({"content": content, "refusal": None})

    understood = QueryUnderstanding(config(), session=session).understand("query", "demo", ())

    assert understood is None


def test_compiler_prompt_constrains_targets_for_logic_queries():
    from codesense.llm.compiler import PROMPT

    assert "only when explicitly requested" in PROMPT
    assert "logic or flow" in PROMPT and "[]" in PROMPT

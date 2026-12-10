"""Provider usage is split into mutually exclusive, query-local token counts."""

import asyncio

import pytest

from codesense.llm.usage import (
    UsageTracker,
    effective_token_count,
    extract_token_usage,
    normalize_anthropic_usage,
    normalize_openai_usage,
    record_active_openai_usage,
    track_usage,
    zero_token_usage,
)


class UsageSession:
    """Fake the transport, retaining real response parsing/accounting behavior."""

    def __init__(self, *bodies):
        self.bodies = list(bodies)

    def post(self, *args, **kwargs):
        body = self.bodies.pop(0)
        if isinstance(body, Exception):
            raise body

        class Response:
            def raise_for_status(self):
                pass

            def json(self):
                return body

        return Response()


def usage_body(content, *, usage=None):
    return {
        "choices": [{"message": {"content": content}}],
        "usage": usage if usage is not None else {"prompt_tokens": 10, "completion_tokens": 2},
    }


def test_openai_usage_subtracts_cached_and_cache_creation_from_prompt_tokens():
    record = normalize_openai_usage(
        {
            "prompt_tokens": 1000,
            "completion_tokens": 150,
            "prompt_tokens_details": {"cached_tokens": 300, "cache_creation_input_tokens": 200},
            "completion_tokens_details": {"reasoning_tokens": 80},
        }
    ).to_dict()
    assert record["usage_available"] is True and record["llm_calls"] == 1
    assert {
        key: record[key]
        for key in (
            "uncached_input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
            "unique_input_tokens",
            "total_input_tokens",
            "output_tokens",
            "reasoning_tokens",
            "total_tokens",
        )
    } == dict(
        zip(
            (
                "uncached_input_tokens",
                "cache_creation_input_tokens",
                "cache_read_input_tokens",
                "unique_input_tokens",
                "total_input_tokens",
                "output_tokens",
                "reasoning_tokens",
                "total_tokens",
            ),
            (500, 200, 300, 700, 1000, 150, 80, 1150),
            strict=True,
        )
    )
    clamped = normalize_openai_usage(
        {
            "prompt_tokens": 10,
            "completion_tokens": 1,
            "prompt_tokens_details": {"cached_tokens": 20, "cache_creation_input_tokens": 5},
        }
    )
    assert (
        clamped.uncached_input_tokens,
        clamped.cache_read_input_tokens,
        clamped.cache_creation_input_tokens,
        clamped.total_tokens,
    ) == (0, 10, 0, 11)


def test_anthropic_usage_sums_exclusive_buckets_and_computes_effective_tokens():
    record = normalize_anthropic_usage(
        {
            "input_tokens": 120,
            "cache_creation_input_tokens": 25750,
            "cache_read_input_tokens": 322722,
            "output_tokens": 4508,
            "thinking_tokens": 0,
        },
        calls=20,
    )
    assert record.unique_input_tokens == 25870
    assert record.total_input_tokens == 348592 and record.total_tokens == 353100
    assert record.reasoning_tokens is None
    assert effective_token_count(record) == pytest.approx(69087.7)
    assert effective_token_count(record, cache_write_weight=1, cache_read_weight=1) == 353100


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
        {"prompt_tokens": 1},
        {"prompt_tokens": True, "completion_tokens": 1},
        {"prompt_tokens": -1, "completion_tokens": 1},
    ],
)
def test_missing_or_partial_usage_never_fabricates_zero(raw):
    record = normalize_openai_usage(raw)
    assert record.usage_available is False and record.llm_calls == 1
    assert record.uncached_input_tokens is record.output_tokens is record.total_tokens is None
    assert effective_token_count(record) is None


def test_zero_token_usage_explicitly_marks_non_llm_route():
    record = zero_token_usage()
    assert record.protocol == "none" and record.llm_calls == 0 and record.usage_available
    assert record.total_tokens == effective_token_count(record) == 0


def test_usage_tracker_accumulates_stages_and_isolates_contextvars():
    raw = {"prompt_tokens": 10, "completion_tokens": 2}
    explicit = UsageTracker()
    with track_usage() as tracker:
        record_active_openai_usage("brief", raw, model="example")
        with track_usage() as nested:
            record_active_openai_usage("codegen", raw)
        record_active_openai_usage("judge", raw, tracker=explicit)
        record_active_openai_usage("codegen", raw)
        record_active_openai_usage("codegen", raw)
    assert tracker.snapshot().total_tokens == 36 and tracker.calls == 3
    assert nested.calls == explicit.calls == 1
    assert [(row["stage"], row["calls"]) for row in tracker.snapshot().to_dict()["stages"]] == [
        ("brief", 1),
        ("codegen", 2),
    ]
    record_active_openai_usage("outside", raw)
    assert tracker.calls == 3
    with track_usage() as partial:
        record_active_openai_usage("brief", raw)
        record_active_openai_usage("codegen", None)
    snapshot = partial.snapshot().to_dict()
    assert not snapshot["usage_available"] and snapshot["llm_calls"] == 2
    assert snapshot["total_tokens"] is None
    assert snapshot["stages"][0]["total_tokens"] == 12
    assert snapshot["stages"][1]["total_tokens"] is None


def test_incomplete_usage_hides_partial_reasoning_but_keeps_known_stage():
    tracker = UsageTracker()
    tracker.record_openai(
        "brief",
        {
            "prompt_tokens": 10,
            "completion_tokens": 100,
            "completion_tokens_details": {"reasoning_tokens": 80},
        },
    )
    tracker.record_openai("codegen", None)
    raw = tracker.snapshot().to_dict()
    assert raw["usage_available"] is False and raw["reasoning_tokens"] is None
    assert raw["stages"][0]["reasoning_tokens"] == 80
    raw["reasoning_tokens"] = 80  # Legacy partial totals must also remain unknown on read.
    assert extract_token_usage({"token_usage": raw}).reasoning_tokens is None


@pytest.mark.parametrize("bad", [True, False, -1, float("nan"), float("inf"), "10"])
def test_effective_token_count_rejects_invalid_mapping_buckets(bad):
    for field in (
        "uncached_input_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "output_tokens",
    ):
        raw = zero_token_usage().to_dict()
        raw[field] = bad
        assert effective_token_count(raw) is None
    assert effective_token_count({**zero_token_usage().to_dict(), "output_tokens": 1.5}) == 1.5


def test_parallel_queries_do_not_share_usage():
    async def request(n):
        with track_usage() as tracker:
            await asyncio.sleep(0)
            record_active_openai_usage("codegen", {"prompt_tokens": n, "completion_tokens": 1})
            await asyncio.sleep(0)
            return tracker.snapshot().total_tokens

    async def run():
        return await asyncio.gather(request(10), request(20))

    assert asyncio.run(run()) == [11, 21]


def test_extract_token_usage_derives_from_legacy_claude_runtime():
    legacy = {
        "usage": {"input_tokens": 10, "output_tokens": 2, "cache_read_input_tokens": 100},
        "num_turns": 3,
    }
    record = extract_token_usage(legacy)
    assert record.protocol == "anthropic_messages" and record.total_tokens == 112
    assert record.llm_calls == 3 and record.unique_input_tokens == 10
    assert (
        extract_token_usage({"token_usage": zero_token_usage().to_dict(), **legacy}).protocol
        == "none"
    )
    assert extract_token_usage({}) is None


def test_legacy_claude_missing_usage_retains_known_calls():
    record = extract_token_usage({"usage": None, "num_turns": 3})
    assert record.llm_calls == 3
    assert record.protocol == "anthropic_messages"
    assert not record.usage_available and record.total_tokens is None


@pytest.mark.parametrize("adapter", ["brief", "understanding", "codegen", "judge"])
def test_transport_failures_are_counted_without_logging_sensitive_exception_text(adapter, caplog):
    from codesense.llm import (
        OpenAICompatibleJudge,
        QueryUnderstanding,
        RetrievalBriefExtractor,
        ScriptGenerator,
    )
    from tests.unit.llm.test_compiler import config

    constructors = {
        "brief": RetrievalBriefExtractor,
        "understanding": QueryUnderstanding,
        "codegen": ScriptGenerator,
        "judge": OpenAICompatibleJudge,
    }
    secret = "private-key-not-for-logs"
    session = UsageSession(RuntimeError(secret))
    tracker = UsageTracker()
    client = constructors[adapter](config(), session=session, usage_tracker=tracker)
    assert client._ask("private prompt") is None
    assert tracker.calls == 1 and not tracker.snapshot().usage_available
    assert secret not in caplog.text and "private prompt" not in caplog.text

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import evaluation.query_mining as query_mining
from evaluation.function_grounding import FunctionGrounder
from evaluation.models import CodeLocation, SearchTaskSegment, ToolCall, TraceCase, TraceEvent
from evaluation.query_mining import (
    MiningBatch,
    build_prompt,
    build_task_query_prompt,
    contains_shell_or_java_path,
    is_pure_direct_lookup,
    is_search_event,
    mine_queries,
    mine_task_queries,
)
from evaluation.task_supervision import SupervisedTask
from evaluation.trace_search import supervise_search_episodes


class _Generator:
    model = "test-model"

    def __init__(self, *answers: str | None) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []

    def generate(self, prompt: str) -> str | None:
        self.prompts.append(prompt)
        return self.answers.pop(0) if self.answers else None


def _valid_response(query: str) -> str:
    return json.dumps(
        {
            "status": "valid",
            "query": query,
            "reason": "The anchor is combined with its behavioral effect.",
            "anchor_terms": ["isPoolLifo"],
            "semantic_constraints": ["changes reusable connection selection"],
        }
    )


def _case(*, two_searches: bool = False) -> TraceCase:
    events = [
        TraceEvent(0, "user", "Pool reuse order can change request behavior."),
        TraceEvent(1, "assistant", "I will inspect pool ordering."),
        TraceEvent(2, "assistant", "", "rg", "rg isPoolLifo src/main/java", None),
        TraceEvent(
            3,
            "tool",
            "",
            "rg",
            None,
            "src/main/java/Pool.java\nsrc/main/java/PoolConfig.java",
        ),
        TraceEvent(
            4,
            "assistant",
            "I will read Pool.java now.",
            "str_replace_editor",
            '{"command":"view","path":"src/main/java/Pool.java"}',
            None,
        ),
        TraceEvent(5, "tool", "", "str_replace_editor", None, "class Pool {}"),
    ]
    if two_searches:
        events.extend(
            [
                TraceEvent(6, "assistant", "I will inspect buffer pressure."),
                TraceEvent(7, "assistant", "", "rg", "rg watermark src/main/java", None),
                TraceEvent(8, "tool", "", "rg", None, "src/main/java/Buffer.java"),
                TraceEvent(
                    9,
                    "assistant",
                    "",
                    "str_replace_editor",
                    '{"command":"view","path":"src/main/java/Buffer.java"}',
                    None,
                ),
            ]
        )
    return TraceCase(
        "acme/project",
        "java",
        "issue-1",
        "trace-1",
        "Pool reuse order can change request behavior.",
        None,
        tuple(events),
        {"metadata": {"reference_patch": {"patch": "SECRET_PATCH"}}},
    )


def test_json_bash_command_with_find_is_a_search_event() -> None:
    event = TraceEvent(
        0,
        "assistant",
        "",
        "bash",
        '{"command": "find /workspace/project -name \\"*.java\\" | xargs '
        'grep -l \\"failonwarnings\\""}',
        None,
    )
    quoted = TraceEvent(
        1,
        "assistant",
        "",
        "bash",
        '\'{"command": "find /workspace/project -name \\"*.java\\""}\'',
        None,
    )

    assert is_search_event(event)
    assert is_search_event(quoted)


def test_prompt_contains_issue_reasoning_action_but_hides_result_and_future() -> None:
    case = _case()
    episode = supervise_search_episodes(case).episodes[0]

    prompt = build_prompt(case, episode, prompt_version="trace-search-v2")

    assert case.issue_statement in prompt
    assert "isPoolLifo" in prompt
    assert "I will inspect pool ordering" in prompt
    assert "src/main/java/Pool.java" not in prompt
    assert "I will read Pool.java now." not in prompt
    assert "SECRET_PATCH" not in prompt
    assert "ZephyrQueue" in prompt
    assert "ObservatorySession" in prompt
    assert "Find where isPoolLifo changes reusable connection selection." not in prompt
    assert "Find Java files that reference PageRequest." not in prompt


def test_mine_queries_propagates_base_commit_from_the_trace() -> None:
    case = replace(_case(), base_commit="deadbeefcafe")

    batch = mine_queries(
        case,
        _Generator(_valid_response("Find where isPoolLifo changes reusable connection selection.")),
    )

    assert batch.queries[0].base_commit == "deadbeefcafe"


@pytest.mark.parametrize(
    ("grounder", "strict_functions"),
    [(None, False), (object(), False), (None, True)],
)
def test_mine_queries_forwards_optional_grounder(
    grounder: object | None,
    strict_functions: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[tuple[object | None, bool]] = []

    def supervise(
        case: TraceCase,
        *,
        grounder: object | None = None,
        strict_functions: bool = False,
    ) -> object:
        received.append((grounder, strict_functions))
        return SimpleNamespace(episodes=(), skip_reasons=(), search_episode_count=0)

    monkeypatch.setattr(query_mining, "supervise_search_episodes", supervise)

    batch = mine_queries(
        _case(),
        _Generator(),
        grounder=grounder,
        strict_functions=strict_functions,
    )

    assert batch.queries == ()
    assert received == [(grounder, strict_functions)]


def test_mine_queries_returns_one_row_per_supervised_episode() -> None:
    response = _valid_response("Find code whose policy changes runtime behavior.")
    generator = _Generator(response, response)

    batch = mine_queries(_case(two_searches=True), generator)

    assert [query.query_id for query in batch.queries] == ["trace-1:2", "trace-1:7"]
    assert batch.search_episode_count == 2
    assert batch.eligible_episode_count == 2
    assert len(generator.prompts) == 2


def _task_response() -> str:
    return json.dumps(
        {
            "tasks": [
                {"event_ids": [1, 2, 3, 4, 5], "summary": "Inspect pool behavior"},
                {"event_ids": [6, 7, 8, 9], "summary": "Inspect buffer behavior"},
            ]
        }
    )


def _batch_response(*items: tuple[int, str | None]) -> str:
    return json.dumps(
        {
            "queries": [
                {"task_index": index, **json.loads(_valid_response(query))}
                if query is not None
                else {"task_index": index, "status": "invalid trace"}
                for index, query in items
            ]
        }
    )


def _symbol_supervision(
    monkeypatch: pytest.MonkeyPatch, *, pool_file_only: bool = False, all_file_only: bool = False
) -> None:
    def supervise(case: TraceCase, segment: SearchTaskSegment, **kwargs: object) -> SupervisedTask:
        if "pool" in segment.summary.lower():
            symbols = () if pool_file_only or all_file_only else ("select",)
            answer = CodeLocation("src/main/java/Pool.java", symbols)
        elif "buffer" in segment.summary.lower():
            classes = () if all_file_only else ("Buffer",)
            answer = CodeLocation("src/main/java/Buffer.java", (), classes)
        else:
            answer = CodeLocation("src/main/java/Unused.java", ())
        return SupervisedTask((answer,), (), (), (), ())

    monkeypatch.setattr(query_mining, "supervise_search_task", supervise)


def test_mine_task_queries_filters_file_only_tasks_before_one_batch_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _symbol_supervision(monkeypatch)
    case = _case(two_searches=True)
    case = replace(
        case,
        events=(
            *case.events,
            TraceEvent(10, "assistant", "", "rg", "rg unused src/main/java"),
            TraceEvent(11, "tool", "", "rg", tool_output="src/main/java/Unused.java"),
        ),
    )
    segmentation = json.loads(_task_response())
    segmentation["tasks"].append({"event_ids": [10, 11], "summary": "Unused search"})
    generator = _Generator(
        json.dumps(segmentation),
        _batch_response(
            (0, "Where could pool ordering alter which connection handles a request?"),
            (1, "What buffering path might amplify write pressure after that choice?"),
        ),
    )

    batch = mine_task_queries(
        case,
        generator,
        segmentation_prompt_version="task-segment-v1",
        query_prompt_version="task-query-v1",
        max_segmentation_prompt_chars=200000,
    )

    assert [query.query_id for query in batch.queries] == ["trace-1:task:0", "trace-1:task:1"]
    assert [query.answer[0].file for query in batch.queries] == [
        "src/main/java/Pool.java",
        "src/main/java/Buffer.java",
    ]
    assert len(generator.prompts) == 2
    assert "Inspect pool behavior" in generator.prompts[1]
    assert "Inspect buffer behavior" in generator.prompts[1]
    assert "Unused search" not in generator.prompts[1]
    assert batch.eligible_episode_count == 2
    assert "no_symbol_gold" in batch.skip_reasons


def test_task_prompt_exposes_all_retained_segments_as_retrospective_evidence() -> None:
    case = _case(two_searches=True)
    prompt = build_task_query_prompt(
        case,
        (
            (0, SearchTaskSegment((1, 2, 3, 4, 5), "Inspect pool behavior")),
            (1, SearchTaskSegment((6, 7, 8, 9), "Inspect buffer behavior")),
        ),
        prompt_version="task-query-v1",
    )

    assert case.issue_statement in prompt
    assert "isPoolLifo" in prompt
    assert "src/main/java/Pool.java" in prompt
    assert "watermark" in prompt
    assert "src/main/java/Buffer.java" in prompt
    assert "SECRET_PATCH" not in prompt
    assert "task_index 0" in prompt and "task_index 1" in prompt
    assert "before searching" in prompt
    assert "retrospective evidence" in prompt
    assert "progressive investigation" in prompt
    assert "not independent summaries of found code" in prompt
    assert "first_search_event_index: 2" in prompt
    assert "first_search_event_index: 7" in prompt
    assert "First search action (retrospective intent clue)" in prompt
    assert "index is earlier than its" in prompt


def test_task_record_has_segment_fields_and_stable_id(monkeypatch: pytest.MonkeyPatch) -> None:
    _symbol_supervision(monkeypatch)
    generator = _Generator(
        _task_response(),
        _batch_response(
            (0, "Where could pool ordering alter which connection handles a request?"),
            (1, "What buffering path might amplify write pressure after that choice?"),
        ),
    )

    records = mine_task_queries(
        _case(two_searches=True),
        generator,
        segmentation_prompt_version="task-segment-v1",
        query_prompt_version="task-query-v1",
        max_segmentation_prompt_chars=200000,
    ).queries

    assert records[0].to_dict()["segment_event_indices"] == [1, 2, 3, 4, 5]
    assert records[0].to_dict()["segment_summary"] == "Inspect pool behavior"
    assert records[0].strategy == "trace-task-generated"
    assert records[0].source_event_indices == (1, 2, 4)
    assert records[0].result_event_indices == (3, 5)
    assert records[1].query_id == "trace-1:task:1"


def test_invalid_query_does_not_drop_other_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    _symbol_supervision(monkeypatch)
    generator = _Generator(
        _task_response(),
        _batch_response(
            (0, None),
            (1, "What buffering path might amplify write pressure after that choice?"),
        ),
    )

    batch = mine_task_queries(
        _case(two_searches=True),
        generator,
        segmentation_prompt_version="task-segment-v1",
        query_prompt_version="task-query-v1",
        max_segmentation_prompt_chars=200000,
    )

    assert [query.query_id for query in batch.queries] == ["trace-1:task:1"]
    assert "non_semantic_query" in batch.skip_reasons


def test_file_only_segment_is_skipped_without_renumbering_later_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _symbol_supervision(monkeypatch, pool_file_only=True)
    generator = _Generator(
        _task_response(),
        _batch_response(
            (1, "What buffering path might amplify write pressure after account changes?")
        ),
    )

    batch = mine_task_queries(
        _case(two_searches=True),
        generator,
        segmentation_prompt_version="task-segment-v1",
        query_prompt_version="task-query-v1",
        max_segmentation_prompt_chars=200000,
    )

    assert [query.query_id for query in batch.queries] == ["trace-1:task:1"]
    assert batch.eligible_episode_count == 1
    assert "no_symbol_gold" in batch.skip_reasons
    assert "task_index 0" not in generator.prompts[1]
    assert "task_index 1" in generator.prompts[1]
    assert "Use the original task_index values" in generator.prompts[1]


def test_no_symbol_gold_avoids_second_model_call(monkeypatch: pytest.MonkeyPatch) -> None:
    _symbol_supervision(monkeypatch, all_file_only=True)
    generator = _Generator(_task_response())

    batch = mine_task_queries(
        _case(two_searches=True),
        generator,
        segmentation_prompt_version="task-segment-v1",
        query_prompt_version="task-query-v1",
        max_segmentation_prompt_chars=200000,
    )

    assert batch.queries == ()
    assert batch.eligible_episode_count == 0
    assert batch.skip_reasons == ("no_symbol_gold", "no_symbol_gold")
    assert len(generator.prompts) == 1


def test_file_only_gold_uses_ast_validated_llm_function_before_query_generation(
    tmp_path: Path,
) -> None:
    source = tmp_path / "src/main/java/Pool.java"
    source.parent.mkdir(parents=True)
    source.write_text("public class Pool { public void select() {} }", encoding="utf-8")
    segmentation = json.dumps(
        {"tasks": [{"event_ids": [1, 2, 3, 4, 5], "summary": "Inspect pool behavior"}]}
    )
    fallback = json.dumps(
        {
            "tasks": [
                {
                    "task_index": 0,
                    "answer": [
                        {"file": "src/main/java/Pool.java", "functions": ["select"], "classes": []}
                    ],
                }
            ]
        }
    )
    generator = _Generator(
        segmentation,
        fallback,
        _batch_response((0, "Find where connection selection changes with pool ordering.")),
    )

    batch = mine_task_queries(
        _case(),
        generator,
        segmentation_prompt_version="task-segment-v1",
        query_prompt_version="task-query-v1",
        max_segmentation_prompt_chars=200000,
        grounder=FunctionGrounder(tmp_path),
    )

    assert len(batch.queries) == 1
    assert batch.queries[0].answer == (CodeLocation("src/main/java/Pool.java", ("select",)),)
    assert batch.queries[0].provenance["answer_source"] == "llm_fallback"
    assert batch.queries[0].provenance["answer_fallback_prompt"] == generator.prompts[1]
    assert batch.queries[0].provenance["answer_fallback_output"] == fallback
    assert len(generator.prompts) == 3
    assert "src/main/java/Pool.java" in generator.prompts[1]
    assert "SECRET_PATCH" not in generator.prompts[1]


@pytest.mark.parametrize(
    ("file", "function"),
    [
        ("src/main/java/Other.java", "select"),
        ("src/main/java/Pool.java", "notDeclared"),
        (["src/main/java/Pool.java"], "select"),
    ],
)
def test_fallback_rejects_symbols_outside_gold_or_java_ast(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, file: object, function: str
) -> None:
    _symbol_supervision(monkeypatch, all_file_only=True)
    source = tmp_path / "src/main/java/Pool.java"
    source.parent.mkdir(parents=True)
    source.write_text("public class Pool { public void select() {} }", encoding="utf-8")
    generator = _Generator(
        json.dumps({"tasks": [{"event_ids": [1, 2, 3, 4, 5], "summary": "Inspect pool"}]}),
        json.dumps(
            {
                "tasks": [
                    {
                        "task_index": 0,
                        "answer": [{"file": file, "functions": [function], "classes": []}],
                    }
                ]
            }
        ),
    )

    batch = mine_task_queries(
        _case(),
        generator,
        segmentation_prompt_version="task-segment-v1",
        query_prompt_version="task-query-v1",
        max_segmentation_prompt_chars=200000,
        grounder=FunctionGrounder(tmp_path),
    )

    assert batch.queries == ()
    assert batch.skip_reasons == ("no_symbol_gold",)
    assert len(generator.prompts) == 2


def test_fallback_accepts_verified_class_and_batches_multiple_tasks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _symbol_supervision(monkeypatch, all_file_only=True)
    root = tmp_path / "src/main/java"
    root.mkdir(parents=True)
    (root / "Pool.java").write_text("public class Pool {}", encoding="utf-8")
    (root / "Buffer.java").write_text("public class Buffer {}", encoding="utf-8")
    generator = _Generator(
        _task_response(),
        json.dumps(
            {
                "tasks": [
                    {
                        "task_index": 0,
                        "answer": [
                            {
                                "file": "src/main/java/Pool.java",
                                "functions": [],
                                "classes": ["Pool"],
                            }
                        ],
                    },
                    {
                        "task_index": 1,
                        "answer": [
                            {
                                "file": "src/main/java/Buffer.java",
                                "functions": [],
                                "classes": ["Buffer"],
                            }
                        ],
                    },
                ]
            }
        ),
        _batch_response(
            (0, "Where could pool ordering alter which connection handles a request?"),
            (1, "What buffering path might amplify write pressure after that choice?"),
        ),
    )

    batch = mine_task_queries(
        _case(two_searches=True),
        generator,
        segmentation_prompt_version="task-segment-v1",
        query_prompt_version="task-query-v1",
        max_segmentation_prompt_chars=200000,
        grounder=FunctionGrounder(tmp_path),
    )

    assert [query.answer[0].classes for query in batch.queries] == [("Pool",), ("Buffer",)]
    assert [query.query_id for query in batch.queries] == ["trace-1:task:0", "trace-1:task:1"]
    assert len(generator.prompts) == 3


def test_fallback_and_deterministic_answers_keep_search_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _symbol_supervision(monkeypatch, pool_file_only=True)
    source = tmp_path / "src/main/java/Pool.java"
    source.parent.mkdir(parents=True)
    source.write_text("public class Pool {}", encoding="utf-8")
    generator = _Generator(
        _task_response(),
        json.dumps(
            {
                "tasks": [
                    {
                        "task_index": 0,
                        "answer": [
                            {
                                "file": "src/main/java/Pool.java",
                                "functions": [],
                                "classes": ["Pool"],
                            }
                        ],
                    }
                ]
            }
        ),
        _batch_response(
            (0, "Where could pool ordering alter which connection handles a request?"),
            (1, "What buffering path might amplify write pressure after that choice?"),
        ),
    )

    batch = mine_task_queries(
        _case(two_searches=True),
        generator,
        segmentation_prompt_version="task-segment-v1",
        query_prompt_version="task-query-v1",
        max_segmentation_prompt_chars=200000,
        grounder=FunctionGrounder(tmp_path),
    )

    assert [query.query_id for query in batch.queries] == ["trace-1:task:0", "trace-1:task:1"]
    assert [query.provenance["answer_source"] for query in batch.queries] == [
        "llm_fallback",
        "deterministic",
    ]
    assert batch.queries[1].answer == (CodeLocation("src/main/java/Buffer.java", (), ("Buffer",)),)


def test_misordered_fallback_batch_does_not_pair_symbols_with_other_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _symbol_supervision(monkeypatch, all_file_only=True)
    generator = _Generator(
        _task_response(),
        json.dumps(
            {
                "tasks": [
                    {"task_index": 1, "answer": []},
                    {"task_index": 0, "answer": []},
                ]
            }
        ),
    )

    batch = mine_task_queries(
        _case(two_searches=True),
        generator,
        segmentation_prompt_version="task-segment-v1",
        query_prompt_version="task-query-v1",
        max_segmentation_prompt_chars=200000,
        grounder=FunctionGrounder(tmp_path),
    )

    assert batch.queries == ()
    assert batch.skip_reasons == ("no_symbol_gold", "no_symbol_gold")
    assert len(generator.prompts) == 2


def test_fallback_prompt_example_uses_actual_task_index() -> None:
    segment = SearchTaskSegment((6, 7, 8, 9), "Inspect buffer behavior")
    supervised = SupervisedTask((CodeLocation("src/main/java/Buffer.java", ()),), (), (), (), ())

    prompt = query_mining._build_answer_fallback_prompt(
        _case(two_searches=True), ((1, segment, supervised),)
    )

    assert 'Format: {"tasks":[{"task_index":1' in prompt


def test_missing_batch_item_does_not_misalign_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    _symbol_supervision(monkeypatch)
    generator = _Generator(
        _task_response(),
        _batch_response((1, "What buffering path might amplify write pressure?")),
    )

    batch = mine_task_queries(
        _case(two_searches=True),
        generator,
        segmentation_prompt_version="task-segment-v1",
        query_prompt_version="task-query-v1",
        max_segmentation_prompt_chars=200000,
    )

    assert batch.queries == ()
    assert "invalid_model_json" in batch.skip_reasons


def test_mine_queries_disambiguates_multiple_search_calls_from_one_event() -> None:
    events = (
        TraceEvent(0, "user", "Two runtime policies are inconsistent."),
        TraceEvent(1, "assistant", "I will inspect both implementations."),
        TraceEvent(
            2,
            "assistant",
            "",
            tool_calls=(
                ToolCall("foo", "rg", "rg Foo src/main/java"),
                ToolCall("bar", "rg", "rg Bar src/main/java"),
            ),
        ),
        TraceEvent(3, "tool", "", tool_output="src/main/java/Foo.java", tool_call_id="foo"),
        TraceEvent(4, "tool", "", tool_output="src/main/java/Bar.java", tool_call_id="bar"),
        TraceEvent(
            5,
            "assistant",
            "",
            "view",
            '{"path":"src/main/java/Foo.java"}',
            None,
        ),
        TraceEvent(
            6,
            "assistant",
            "",
            "view",
            '{"path":"src/main/java/Bar.java"}',
            None,
        ),
    )
    case = TraceCase(
        "acme/project",
        "java",
        "issue-1",
        "trace-1",
        "Two runtime policies are inconsistent.",
        None,
        events,
        {},
    )
    response = _valid_response("Find code whose policy changes runtime behavior.")

    batch = mine_queries(
        case,
        _Generator(response, response),
        strict_functions=True,
    )

    assert [query.query_id for query in batch.queries] == ["trace-1:2:0", "trace-1:2:1"]


def test_mine_queries_share_one_trace_answer() -> None:
    response = _valid_response("Find code whose policy changes runtime behavior.")
    original = _case(two_searches=True)
    case = replace(
        original,
        answer=(CodeLocation("src/main/java/Pool.java", ("select",)),),
        events=(
            *original.events,
            TraceEvent(
                10,
                "assistant",
                "",
                tool_calls=(
                    ToolCall(
                        "finish-1",
                        "finish",
                        '{"message":"Updated Pool.select() in src/main/java/Pool.java."}',
                    ),
                ),
            ),
        ),
    )

    batch = mine_queries(case, _Generator(response, response))

    expected = (CodeLocation("src/main/java/Pool.java", ("select",)),)
    assert [query.trace_answer for query in batch.queries] == [expected, expected]


def test_mined_query_contains_episode_supervision_and_provenance() -> None:
    batch = mine_queries(
        _case(),
        _Generator(_valid_response("Find where isPoolLifo changes reusable connection selection.")),
    )

    query = batch.queries[0]
    assert [location.file for location in query.answer] == ["src/main/java/Pool.java"]
    assert [location.file for location in query.candidate_answers] == [
        "src/main/java/PoolConfig.java"
    ]
    assert query.anchor_terms == ("isPoolLifo",)
    assert query.semantic_constraints == ("changes reusable connection selection",)
    assert query.source_event_indices == (1, 2)
    assert query.result_event_indices == (3,)
    assert query.strategy == "trace-search-generated"
    assert query.provenance["model"] == "test-model"
    assert query.provenance["prompt_version"] == "trace-search-v3"
    assert query.provenance["candidate_count"] == 1


def test_exact_anchor_with_behavior_passes_but_missing_constraint_fails() -> None:
    accepted = mine_queries(
        _case(),
        _Generator(_valid_response("Find where isPoolLifo changes reusable connection selection.")),
    )
    rejected = mine_queries(
        _case(),
        _Generator(
            json.dumps(
                {
                    "status": "valid",
                    "query": "Locate calls to isPoolLifo.",
                    "reason": "Direct lookup.",
                    "anchor_terms": ["isPoolLifo"],
                    "semantic_constraints": [],
                }
            )
        ),
    )

    assert len(accepted.queries) == 1
    assert rejected.queries == ()
    assert rejected.skip_reasons == ("missing_semantic_constraint",)


def test_direct_lookup_with_claimed_constraint_is_still_rejected() -> None:
    response = json.dumps(
        {
            "status": "valid",
            "query": "Locate calls to isPoolLifo.",
            "reason": "Direct lookup.",
            "anchor_terms": ["isPoolLifo"],
            "semantic_constraints": ["changes connection selection"],
        }
    )

    batch = mine_queries(_case(), _Generator(response))

    assert batch.queries == ()
    assert batch.skip_reasons == ("direct_lookup_query",)


@pytest.mark.parametrize(
    ("query", "shell_or_path", "direct"),
    [
        ("rg isPoolLifo src/main/java", True, False),
        ("Search for Pool.java", True, False),
        ("Find Java files that reference PageRequest.", False, True),
        ("Find where isPoolLifo changes reusable connection selection.", False, False),
    ],
)
def test_semantic_gate_classifiers(query: str, shell_or_path: bool, direct: bool) -> None:
    assert contains_shell_or_java_path(query) is shell_or_path
    assert is_pure_direct_lookup(query) is direct


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (None, "generator_failed"),
        ("not valid JSON", "invalid_model_json"),
        ('{"status":"invalid trace"}', "non_semantic_query"),
    ],
)
def test_mine_queries_isolates_generation_failures_without_retry(
    response: str | None, reason: str
) -> None:
    generator = _Generator(response)

    batch = mine_queries(_case(), generator)

    assert batch == MiningBatch((), (reason,), 1, 1)
    assert len(generator.prompts) == 1


def test_mine_queries_skips_trace_without_search_supervision_before_model_call() -> None:
    case = _case()
    no_search = TraceCase(
        case.repo,
        case.language,
        case.instance_id,
        case.trajectory_id,
        case.issue_statement,
        case.base_commit,
        case.events[:2],
        case.raw,
    )
    generator = _Generator("unused")

    batch = mine_queries(no_search, generator)

    assert batch.queries == ()
    assert batch.search_episode_count == 0
    assert batch.eligible_episode_count == 0
    assert generator.prompts == []

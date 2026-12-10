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


def test_issue_problem_only_strips_requirements_and_interface_with_short_fallback():
    problem = (
        "Multipart requests ignore the attachment encoding when preparing outgoing HTTP data. " * 2
    )
    for header in ("## Requirements", "## Interface", "## requirements"):
        assert query_mining._issue_problem_only(problem + "\n" + header + "\nsecret") == (
            problem.strip(),
            True,
        )
    assert query_mining._issue_problem_only("Short\n## Requirements\nsecret") == (
        "Short\n## Requirements\nsecret",
        False,
    )
    assert query_mining._issue_problem_only(problem) == (problem, False)


def test_extract_forbidden_symbols_keeps_code_identifiers_and_exempts_domain_terms():
    case = TraceCase(
        "org/repo",
        "python",
        "issue",
        "trace",
        "problem",
        "base",
        (
            TraceEvent(
                1,
                "assistant",
                "",
                tool_calls=(
                    ToolCall(
                        "s",
                        "bash",
                        "rg 'PrioritizedISBN|_get_next_task_from_state|HTTP|QObject|Solr' .",
                    ),
                ),
            ),
            TraceEvent(2, "tool", "", tool_call_id="s", tool_output="pkg/play_iterator.py"),
        ),
        {},
    )
    task = SupervisedTask(
        (
            CodeLocation(
                "pkg/play_iterator.py", ("prepare_multipart", "Encoder.encode"), ("PlayIterator",)
            ),
            CodeLocation("pkg/utils.py", ("HTTP", "encode"), ("QObject",)),
        ),
        (),
        (),
        (1,),
        (2,),
    )
    symbols = query_mining._extract_forbidden_symbols(
        case,
        SearchTaskSegment((1, 2), "ignored"),
        task,
        problem_text="HTTP QObject Solr and prepare_multipart with Encoder encode",
        prior_text="",
    )
    assert {
        "prepare_multipart",
        "_get_next_task_from_state",
        "PrioritizedISBN",
        "PlayIterator",
        "play_iterator",
        "Encoder.encode",
    } <= symbols
    assert not {"HTTP", "QObject", "Solr", "utils", "encode", "Encoder"} & symbols


def _ordinary_word_gold_symbols():
    """Cover gold names whose ordinary meanings must remain usable in queries."""
    case = TraceCase("org/repo", "python", "issue", "trace", "Issue", "base", (), {})
    locations = (
        CodeLocation(
            "pkg/urls.py",
            ("MerakiModule.request", "lower.parse", "match"),
            ("Application", "Submit", "List", "String"),
        ),
        CodeLocation(
            "pkg/parse.py",
            ("prepare_multipart", "HostState.__str__", "_private_attr"),
            ("PlayIterator", "PrioritizedISBN"),
        ),
        *(
            CodeLocation(f"pkg/{stem}.py", ())
            for stem in ("linear", "match", "configtypes", "eventfilter", "modeman", "textbase")
        ),
    )
    task = SupervisedTask(locations, (), (), (), ())
    return query_mining._extract_forbidden_symbols(
        case,
        SearchTaskSegment((), "Find behavior"),
        task,
        problem_text="HTTP requests involve parsing and matching for submitted applications.",
        prior_text="No symbols have been observed yet.",
    )


def test_plain_gold_words_do_not_trigger_query_or_focus_leakage():
    symbols = _ordinary_word_gold_symbols()
    assert not symbols & {
        "request",
        "parse",
        "match",
        "urls",
        "linear",
        "Application",
        "Submit",
        "List",
        "String",
        "configtypes",
        "eventfilter",
        "modeman",
        "textbase",
    }
    query = query_mining.GeneratedQuery(
        "How does the application submit an HTTP request and parse a list of string values?",
        "Investigate existing request processing.",
        (),
        ("request processing",),
    )
    assert query_mining._exploratory_query_error(query, forbidden_symbols=symbols) is None
    focus = "Understand how the application submits requests and parses a string into a list."
    generator = _Generator()
    assert query_mining._sanitize_goal_focus(
        focus, generator=generator, forbidden_symbols=symbols
    ) == (focus, False, 0)
    assert generator.prompts == []


@pytest.mark.parametrize(
    "symbol",
    [
        "MerakiModule.request",
        "lower.parse",
        "HostState.__str__",
        "prepare_multipart",
        "_private_attr",
        "PlayIterator",
        "PrioritizedISBN",
    ],
)
def test_structured_gold_identifiers_still_trigger_leakage(symbol):
    symbols = _ordinary_word_gold_symbols()
    assert symbol in symbols
    assert query_mining._find_leaked_terms("Investigate " + symbol + " behavior.", symbols) == (
        symbol,
    )


@pytest.mark.parametrize("path", ["parse.py", "urls.py", "configtypes.py", "pkg/configtypes.py"])
def test_plain_module_stems_remain_allowed_but_file_paths_are_rejected(path):
    symbols = _ordinary_word_gold_symbols()
    generated = query_mining.GeneratedQuery(
        "How are values handled by " + path + "?",
        "Inspect existing behavior.",
        (),
        ("value handling",),
    )
    assert (
        query_mining._exploratory_query_error(generated, forbidden_symbols=symbols)
        == "query_leaks_result"
    )


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("Where should a new debug helper be added for Qt objects?", "design_or_fix_query"),
        (
            "How can legacy states be replaced while preserving backward "
            "compatibility through warnings?",
            "design_or_fix_query",
        ),
        ("How does prepare_multipart encode outgoing HTTP file attachments?", "query_leaks_symbol"),
        ("Where are requests assembled, and how are files encoded?", "compound_or_verbose_query"),
        ("How does startup work? Where are settings resolved?", "compound_or_verbose_query"),
        ("How are multipart file attachments encoded when preparing outgoing HTTP requests?", None),
        (
            "How are play iterator run and failure states checked across "
            "executor and strategy plugins?",
            None,
        ),
    ],
)
def test_exploratory_query_error_rejects_design_voice_symbol_leak_and_compound_queries(
    query, expected
):
    generated = query_mining.GeneratedQuery(
        query, "Investigate existing behavior", (), ("behavior",)
    )
    assert (
        query_mining._exploratory_query_error(
            generated, forbidden_symbols=frozenset({"prepare_multipart"})
        )
        == expected
    )


def test_leak_detection_matches_whole_symbols_and_masks_paths():
    text = (
        "Read pkg/urls.py and PREPARE_MULTIPART; multipart is a domain concept, "
        "not prepare_multipart_extra."
    )
    leaked = query_mining._find_leaked_terms(text, frozenset({"prepare_multipart"}))
    assert set(leaked) == {"pkg/urls.py", "PREPARE_MULTIPART"}
    masked = query_mining._mask_leaked_terms(text, leaked)
    assert "urls.py" not in masked and "PREPARE_MULTIPART" not in masked
    assert "prepare_multipart_extra" in masked


@pytest.mark.parametrize(
    "path",
    [
        "config/request.json",
        ".github/workflows/check.yaml",
        "src/main/resources",
        "request.json",
        "./modules/attachments",
    ],
)
def test_focus_and_query_gates_detect_configuration_and_directory_paths(path):
    focus = "Understand request parameter loading from " + path
    generator = _Generator(focus)
    sanitized, changed, calls = query_mining._sanitize_goal_focus(
        focus, generator=generator, forbidden_symbols=frozenset()
    )
    assert changed and calls == 1 and path not in sanitized
    generated = query_mining.GeneratedQuery(
        "How are request parameters read from " + path + "?",
        "Existing behavior",
        (),
        ("parameter loading",),
    )
    assert query_mining._exploratory_query_error(generated) == "query_leaks_result"
    assert not query_mining._find_leaked_terms(
        "Understand input/output and client/server interactions.", frozenset()
    )


def test_forbidden_symbols_use_native_argument_fallback_and_call_id():
    case = TraceCase(
        "org/repo",
        "python",
        "issue",
        "trace",
        "Issue",
        "base",
        (
            TraceEvent(1, "assistant", "rg secret_marker .", "bash", tool_call_id="a"),
            TraceEvent(2, "tool", "", tool_call_id="a", tool_output="pkg/a.py"),
        ),
        {},
    )
    task = SupervisedTask((CodeLocation("pkg/a.py", ()),), (), (), (1,), (2,))
    assert "secret_marker" in query_mining._extract_forbidden_symbols(
        case, SearchTaskSegment((1, 2), "Mechanism", 1), task, problem_text="Issue", prior_text=""
    )


def test_stage2_prompt_physically_excludes_spec_and_search_observations():
    prompt = query_mining._stage2_query_prompt(
        problem_statement=(
            "Observed request behavior.\n## Requirements\nSPEC_SECRET\n"
            "## Interface\nPRIVATE_INTERFACE"
        ),
        version="fixture",
        task_index=1,
        cutoff=7,
        prior="PRIOR_ALLOWED",
        overview="",
        before="Check the existing request mechanism",
        goal_focus="Understand how attachments are encoded.",
    )
    assert "Observed request behavior." in prompt and "PRIOR_ALLOWED" in prompt
    assert "Understand how attachments are encoded." in prompt
    assert not any(
        word in prompt
        for word in (
            "Requirements",
            "Interface",
            "SPEC_SECRET",
            "PRIVATE_INTERFACE",
            "CURRENT SEARCH AND LATER OBSERVATIONS",
            "BETWEEN SEARCHES",
            "FOLLOWUP",
        )
    )
    assert "26" in prompt and "backward compatibility" in prompt
    assert prompt.count("Bad:") == prompt.count("Good:") == 3


def test_sanitize_goal_focus_rewrites_once_then_masks_remaining_leaks():
    forbidden = frozenset({"prepare_multipart"})
    generator = _Generator("Understand attachment encoding.")
    assert query_mining._sanitize_goal_focus(
        "Understand HTTP requests.", generator=generator, forbidden_symbols=forbidden
    ) == ("Understand HTTP requests.", False, 0)
    assert not generator.prompts
    assert query_mining._sanitize_goal_focus(
        "Locate prepare_multipart", generator=generator, forbidden_symbols=forbidden
    ) == ("Understand attachment encoding.", True, 1)
    for raw in (None, "Read urls.py and prepare_multipart"):
        generator = _Generator(raw)
        focus, sanitized, count = query_mining._sanitize_goal_focus(
            "Read urls.py and prepare_multipart", generator=generator, forbidden_symbols=forbidden
        )
        assert sanitized and count == len(generator.prompts) == 1
        assert "urls.py" not in focus and "prepare_multipart" not in focus
        assert "the relevant component" in focus


def test_stage1_parser_preserves_valid_summaries_when_query_fields_are_invalid():
    result, error = query_mining._parse_stage1_payload(
        {
            "task_index": 2,
            "actions": [{"text": "Observed behavior", "event_ids": [5]}],
            "findings": [],
            "exploratory": "not a boolean",
        },
        task_index=2,
        allowed_event_ids={5},
        context_only=False,
    )
    assert error and result.context[0].text == "Observed behavior"
    result, error = query_mining._parse_stage1_payload(
        {"task_index": 2, "actions": [], "findings": []},
        task_index=2,
        allowed_event_ids={5},
        context_only=True,
    )
    assert error is None and result.context == ()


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


def _context_response(index=0, **fields):
    return json.dumps(
        {
            "task_index": index,
            "exploratory": True,
            "goal_focus": "Understand attachment encoding during request preparation.",
            "non_exploratory_reason": "",
            "actions": [],
            "findings": [],
            "open_questions": [],
            **fields,
        }
    )


def _blind_response(
    index=0,
    query="How are file attachments encoded when preparing outgoing HTTP requests?",
    **fields,
):
    return json.dumps(
        {
            "task_index": index,
            "status": "valid",
            "query": query,
            "reason": "The issue describes inconsistent attachment encoding.",
            "anchor_terms": ["HTTP", "attachment encoding"],
            "semantic_constraints": ["encoding responsibilities across request preparation"],
            "query_basis_event_ids": [],
            **fields,
        }
    )


def _two_stage_case(tmp_path, *, two_tasks=False):
    path = tmp_path / "pkg/loader.py"
    path.parent.mkdir()
    source = "def secret_helper(): # SEARCH_OUTPUT_SECRET\n    return 1\n"
    path.write_text(source)
    problem = (
        "Outgoing HTTP request attachments are encoded inconsistently. "
        "Users cannot predict payload encoding across requests."
    )
    issue = (
        problem + "\n## Requirements\nEdit secret_helper in pkg/loader.py."
        "\n## Interface\nSPEC_INTERFACE_SECRET"
    )
    events = [TraceEvent(0, "user", issue)]
    for start in (1, 6) if two_tasks else (1,):
        events.extend(
            (
                TraceEvent(
                    start,
                    "assistant",
                    "Check existing attachment preparation.",
                    tool_calls=(
                        ToolCall(f"s{start}", "bash", "rg -n secret_helper pkg/loader.py"),
                    ),
                ),
                TraceEvent(
                    start + 1,
                    "tool",
                    "",
                    tool_output="pkg/loader.py:1:def secret_helper(): # SEARCH_OUTPUT_SECRET",
                    tool_call_id=f"s{start}",
                ),
                TraceEvent(
                    start + 2,
                    "assistant",
                    "",
                    tool_calls=(ToolCall(f"r{start}", "bash", "cat pkg/loader.py"),),
                ),
                TraceEvent(start + 3, "tool", "", tool_output=source, tool_call_id=f"r{start}"),
                TraceEvent(start + 4, "assistant", "Use secret_helper in pkg/loader.py."),
            )
        )
    case = TraceCase(
        "org/repo",
        "python",
        "issue",
        "trace",
        issue,
        "base",
        tuple(events),
        {"workspace_root": "/app"},
    )
    segments = json.dumps(
        {
            "tasks": [
                {"event_ids": [start, start + 1], "summary": "SUMMARY_SECRET"}
                for start in ((1, 6) if two_tasks else (1,))
            ]
        }
    )
    return case, FunctionGrounder(tmp_path, language="python"), segments


def test_sequential_two_stage_isolates_requirements_and_search_results_from_stage2(tmp_path):
    case, grounder, segments = _two_stage_case(tmp_path)
    generator = _Generator(
        segments, _context_response(), _blind_response(query_basis_event_ids=[1])
    )
    batch = _mine_python(
        case, generator, grounder, query_mode="sequential", context_prompt_version="context-fixture"
    )
    assert len(batch.queries) == 1
    context, blind = generator.prompts[1:]
    assert "## Requirements" in context and "SEARCH_OUTPUT_SECRET" in context
    assert "SUMMARY_SECRET" not in context
    assert not any(
        secret in blind
        for secret in (
            "## Requirements",
            "## Interface",
            "secret_helper",
            "SPEC_INTERFACE_SECRET",
            "pkg/loader.py",
            "rg -n",
            "SEARCH_OUTPUT_SECRET",
            "SUMMARY_SECRET",
        )
    )
    row = batch.queries[0]
    assert row.issue_statement == case.issue_statement
    assert row.provenance["context_prompt_version"] == "context-fixture"
    assert row.provenance["issue_stripped_spec"] is True
    assert row.provenance["goal_focus_sanitized"] is False
    assert row.provenance["query_rewritten"] is False
    assert row.provenance["query_basis_event_ids"] == [1]
    assert batch.stage1_calls == batch.stage2_calls == 1
    assert batch.sequential_calls == 2


def test_sequential_stage1_non_exploratory_skips_stage2_but_keeps_history(tmp_path):
    case, grounder, segments = _two_stage_case(tmp_path, two_tasks=True)
    generator = _Generator(
        segments,
        _context_response(
            exploratory=False,
            goal_focus="",
            non_exploratory_reason="Single exact symbol lookup",
            findings=[{"text": "EARLIER_OBSERVATION", "event_ids": [2]}],
        ),
        _context_response(1),
        _blind_response(1, query_basis_event_ids=[2]),
    )
    batch = _mine_python(case, generator, grounder, query_mode="sequential")
    assert [row.query_id for row in batch.queries] == ["trace:task:1"]
    assert (
        "EARLIER_OBSERVATION" in generator.prompts[2]
        and "EARLIER_OBSERVATION" in generator.prompts[3]
    )
    assert batch.stage1_calls == 2 and batch.stage2_calls == 1
    assert batch.skip_reasons == ("non_semantic_query",)


def test_goal_focus_gate_records_rewrite_audit_before_blind_stage(tmp_path):
    case, grounder, segments = _two_stage_case(tmp_path)
    bad_focus = "Read pkg/loader.py and secret_helper"
    generator = _Generator(
        segments, _context_response(goal_focus=bad_focus), bad_focus, _blind_response()
    )
    batch = _mine_python(case, generator, grounder, query_mode="sequential")
    assert len(batch.queries) == 1 and batch.goal_focus_rewrite_calls == 1
    provenance = batch.queries[0].provenance
    assert provenance["goal_focus_sanitized"] is True
    assert provenance["goal_focus_rewrite"]["output"] == bad_focus
    assert (
        "secret_helper" not in generator.prompts[-1]
        and "pkg/loader.py" not in generator.prompts[-1]
    )
    assert "SPEC_INTERFACE_SECRET" not in generator.prompts[2]


@pytest.mark.parametrize("persistent", [False, True])
@pytest.mark.parametrize(
    "violation", ["design_or_fix_query", "query_leaks_symbol", "invalid_query_basis"]
)
def test_sequential_stage2_rewrites_once_on_violation_and_drops_persistent_violation(
    tmp_path, persistent, violation
):
    case, grounder, segments = _two_stage_case(tmp_path)
    bad = {
        "design_or_fix_query": _blind_response(query="Where should a new debug helper be added?"),
        "query_leaks_symbol": _blind_response(
            query="How does secret_helper prepare outgoing attachment encoding?"
        ),
        "invalid_query_basis": _blind_response(query_basis_event_ids=[2]),
    }[violation]
    generator = _Generator(
        segments, _context_response(), bad, bad if persistent else _blind_response()
    )
    batch = _mine_python(case, generator, grounder, query_mode="sequential")
    assert batch.query_rewrite_calls == 1 and batch.sequential_calls == 3
    assert batch.stage1_calls == batch.stage2_calls == 1
    assert len(generator.prompts) == 4
    assert "Violation: " + violation in generator.prompts[-1]
    assert "SEARCH_OUTPUT_SECRET" not in generator.prompts[-1]
    if persistent:
        assert not batch.queries and batch.skip_reasons == (violation,)
        assert batch.task_diagnostics[0]["skip_reason"] == violation
    else:
        assert batch.queries[0].provenance["query_rewritten"] is True
        assert batch.queries[0].provenance["query_rewrite_reason"] == violation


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


def _python_mining_case(tmp_path: Path) -> tuple[TraceCase, FunctionGrounder]:
    names = ["catalog", "loader", "cache", "unused"]
    (tmp_path / "pkg").mkdir()
    for name in names:
        (tmp_path / f"pkg/{name}.py").write_text(
            f"async def {name}_entry():\n    return 1\n\ndef {name}_policy():\n    return 2\n"
        )
    events = [
        TraceEvent(0, "assistant", "I will explore how startup resolves and reuses settings."),
        TraceEvent(1, "assistant", "", "bash", "ls"),
        TraceEvent(2, "tool", "", tool_output="pkg\ndocs"),
        TraceEvent(3, "assistant", "BOUNDARY_SENTINEL", "bash", "head -n 1 pkg/catalog.py"),
        TraceEvent(4, "tool", "", tool_output="EARLY_READ_OUTPUT_SENTINEL"),
        TraceEvent(5, "assistant", "", "bash", "ls pkg"),
        TraceEvent(6, "tool", "", tool_output="unused.py"),
        TraceEvent(7, "assistant", "", "bash", "grep -n entry pkg/loader.py"),
        TraceEvent(8, "tool", "", tool_output="1:SEARCH_RESULT_SENTINEL"),
        TraceEvent(9, "assistant", "", "bash", "cat pkg/loader.py"),
        TraceEvent(10, "tool", "", tool_output="async def loader_entry():\n    return 1"),
        TraceEvent(11, "assistant", "", "bash", "rg -n entry pkg/cache.py"),
        # Keep both searches file-level: these fixtures exercise batched symbol fallback.
        TraceEvent(12, "tool", "", tool_output="pkg/cache.py:1:SEARCH_RESULT_SENTINEL"),
        TraceEvent(13, "assistant", "", "bash", "cat pkg/cache.py"),
        TraceEvent(14, "tool", "", tool_output="async def cache_entry():\n    return 1"),
        TraceEvent(
            15,
            "assistant",
            "",
            "finish",
            '{"message":"Updated pkg/loader.py loader_entry and PATCH_SENTINEL."}',
        ),
    ]
    case = TraceCase(
        "org/repo",
        "python",
        "issue",
        "run",
        "Settings disagree during startup.\nRequirements: reuse defaults.",
        "BASE_SENTINEL",
        tuple(events),
        {"workspace_root": "/app", "patch": "PATCH_SENTINEL"},
        (CodeLocation("pkg/loader.py", ("loader_entry",)),),
    )
    return case, FunctionGrounder(tmp_path, language="python")


def _python_segments(*, search_only: bool = False) -> str:
    return json.dumps(
        {
            "tasks": [
                {"event_ids": [5, 6], "summary": "ENUMERATION_SENTINEL"},
                {
                    "event_ids": [7, 8] if search_only else [7, 8, 9, 10],
                    "summary": "LOADER_SEGMENT_SENTINEL",
                },
                {
                    "event_ids": [11, 12] if search_only else [11, 12, 13, 14],
                    "summary": "CACHE_SEGMENT_SENTINEL",
                },
            ]
        }
    )


def _fallback_rows(*answers: list[CodeLocation]) -> str:
    return json.dumps(
        {
            "tasks": [
                {"task_index": index, "answer": [item.to_dict() for item in answer]}
                for index, answer in enumerate(answers, start=1)
            ]
        }
    )


def _mine_python(case: TraceCase, generator: _Generator, grounder: FunctionGrounder, **kwargs):
    return mine_task_queries(
        case,
        generator,
        segmentation_prompt_version="fixture-segment",
        query_prompt_version="fixture-query",
        max_segmentation_prompt_chars=100000,
        grounder=grounder,
        **kwargs,
    )


def test_python_slice_fallback_uses_only_confirmed_files(tmp_path: Path) -> None:
    case, grounder = _python_mining_case(tmp_path)
    bad = [
        CodeLocation("pkg/unused.py", ("unused_entry",)),
        CodeLocation("pkg/loader.py", ("new_entry",)),
    ]
    good = [CodeLocation("pkg/cache.py", ("cache_entry",))]
    query = json.loads(_valid_response("How startup settings are cached across requests"))
    generator = _Generator(
        _python_segments(),
        _fallback_rows(bad, good),
        json.dumps({"queries": [{**query, "task_index": 2}]}),
    )
    batch = _mine_python(case, generator, grounder)
    assert batch.skip_reasons == ("no_task_gold", "no_symbol_gold")
    assert batch.queries[0].query_id == "run:task:2"
    assert batch.queries[0].answer == tuple(good)
    assert batch.queries[0].trace_answer == (CodeLocation("pkg/loader.py", ("loader_entry",)),)
    assert "task_index 1" in generator.prompts[1]
    assert "ENUMERATION_SENTINEL" not in generator.prompts[1]
    assert "PATCH_SENTINEL" not in generator.prompts[1]


def test_sequential_mining_carries_only_evidence_available_at_each_search(tmp_path: Path) -> None:
    case, grounder = _python_mining_case(tmp_path)
    segments = json.loads(_python_segments(search_only=True))
    query = json.loads(_valid_response("How startup settings are cached across requests"))
    loader = CodeLocation("pkg/loader.py", ("loader_entry",))
    cache = CodeLocation("pkg/cache.py", ("cache_entry",))
    generator = _Generator(
        json.dumps(segments),
        _fallback_rows([loader], [cache]),
        json.dumps(
            {
                "task_index": 0,
                "status": "context_only",
                "actions": [{"text": "ENUMERATED_MODULES", "event_ids": [5]}],
                "findings": [
                    {"text": "EARLY_FINDING", "event_ids": [6]},
                    {"text": "INVALID_EVIDENCE", "event_ids": [True]},
                ],
            }
        ),
        _context_response(1, findings=[{"text": "LOADER_FINDING", "event_ids": [8]}]),
        _blind_response(1, query=query["query"], query_basis_event_ids=[8]),
        _blind_response(1, query=query["query"], query_basis_event_ids=[8]),
        _context_response(2),
        json.dumps(
            {
                **query,
                "task_index": 2,
                "query_basis_event_ids": [8],
                "actions": [],
                "findings": [],
            }
        ),
    )

    batch = _mine_python(case, generator, grounder, query_mode="sequential")

    assert batch.skip_reasons == ("no_task_gold", "invalid_query_basis")
    assert batch.sequential_calls == 6
    assert batch.stage1_calls == 3 and batch.stage2_calls == 2 and batch.query_rewrite_calls == 1
    assert batch.sequential_attempts[0]["before_search_event_ids"] == [0, 1, 2, 3]
    assert batch.sequential_attempts[1]["prior_context_event_ids"] == [5, 6]
    assert batch.sequential_attempts[1]["skip_reason"] == "invalid_query_basis"
    assert batch.sequential_attempts[2]["prior_context_event_ids"] == [5, 6, 8]
    assert len(batch.queries) == 1
    record = batch.queries[0]
    assert record.query_id == "run:task:2"
    assert record.answer == (cache,)
    assert record.trace_answer == (loader,)
    assert record.provenance["first_search_event_index"] == 11
    assert record.provenance["query_basis_event_ids"] == [8]
    assert "ENUMERATED_MODULES" in generator.prompts[3]
    assert "LOADER_FINDING" not in generator.prompts[3]
    assert "EARLY_FINDING" in generator.prompts[7]
    assert "LOADER_FINDING" in generator.prompts[7]
    assert "INVALID_EVIDENCE" not in generator.prompts[7]
    assert "PATCH_SENTINEL" not in generator.prompts[7]
    assert "SEARCH_RESULT_SENTINEL" not in generator.prompts[7]


def test_sequential_mining_continues_after_a_failed_summary(tmp_path: Path) -> None:
    case, grounder = _python_mining_case(tmp_path)
    loader = CodeLocation("pkg/loader.py", ("loader_entry",))
    cache = CodeLocation("pkg/cache.py", ("cache_entry",))
    query = json.loads(_valid_response("How startup settings are cached across requests"))
    final = {
        **query,
        "task_index": 2,
        "query_basis_event_ids": [6],
        "actions": [],
        "findings": [],
    }
    generator = _Generator(
        _python_segments(search_only=True),
        _fallback_rows([loader], [cache]),
        json.dumps(
            {
                "task_index": 0,
                "status": "context_only",
                "actions": [{"text": "Prior action", "event_ids": [5]}],
                "findings": [
                    {"text": "Prior finding", "event_ids": [6]},
                    {"text": " prior   finding ", "event_ids": [6]},
                ],
            }
        ),
        "broken JSON",
        _context_response(2),
        json.dumps(final),
    )
    batch = _mine_python(
        case, generator, grounder, query_mode="sequential", max_prior_context_chars=95
    )
    assert batch.skip_reasons == ("no_task_gold", "invalid_model_json")
    assert batch.queries[0].query_id == "run:task:2"
    assert len(batch.queries[0].provenance["prior_context"]) == 1
    assert batch.queries[0].provenance["dropped_prior_context"] == 2
    assert "Prior action" not in generator.prompts[-1]


def test_sequential_mining_ends_at_last_slice_with_symbols(tmp_path: Path) -> None:
    case, grounder = _python_mining_case(tmp_path)
    loader = CodeLocation("pkg/loader.py", ("loader_entry",))
    query = json.loads(_valid_response("How default settings are resolved during startup"))
    generator = _Generator(
        _python_segments(search_only=True),
        _fallback_rows([loader], []),
        json.dumps({"task_index": 0, "status": "context_only", "actions": [], "findings": []}),
        _context_response(1),
        json.dumps(
            {**query, "task_index": 1, "query_basis_event_ids": [], "actions": [], "findings": []}
        ),
    )
    batch = _mine_python(case, generator, grounder, query_mode="sequential")
    assert [row.query_id for row in batch.queries] == ["run:task:1"]
    assert batch.sequential_calls == 3
    assert batch.skip_reasons == ("no_task_gold", "no_symbol_gold")

    no_symbols = _Generator(_python_segments(search_only=True), _fallback_rows([], []))
    batch = _mine_python(case, no_symbols, grounder, query_mode="sequential")
    assert not batch.queries
    assert batch.sequential_calls == 0
    assert len(no_symbols.prompts) == 2


@pytest.mark.parametrize("extracted", [True, False])
@pytest.mark.parametrize(
    "command",
    [
        "cd /app && grep -n entry pkg/loader.py",
        "cd /app && sed -n '1,2p' pkg/catalog.py && grep -n entry pkg/loader.py",
    ],
)
def test_compound_search_extracts_only_its_paired_output(
    tmp_path: Path, extracted: bool, command: str
) -> None:
    case, grounder = _python_mining_case(tmp_path)
    file = tmp_path / "pkg/loader.py"
    file.write_text(file.read_text() + "\n\nclass SettingsLoader:\n    pass\n")
    event = case.events[7]
    events = (
        *case.events[:7],
        replace(
            event,
            tool_name=None,
            tool_input=None,
            tool_calls=(ToolCall("search", "bash", command), ToolCall("sibling", "bash", "pwd")),
        ),
        TraceEvent(
            8,
            "tool",
            "",
            tool_output="1:async def loader_entry():\n8:class SettingsLoader:",
            tool_call_id="search",
        ),
        TraceEvent(9, "tool", "", tool_output="SIBLING_SENTINEL", tool_call_id="sibling"),
        TraceEvent(10, "assistant", "Use loader_entry and SettingsLoader from pkg/loader.py."),
        *case.events[11:],
    )
    raw_segments = json.dumps(
        {"tasks": [{"event_ids": [7, 8], "summary": "Locate settings loading"}]}
    )
    raw_results = json.dumps(
        {
            "operations": [
                {
                    "kind": "search",
                    "file": "/app/pkg/loader.py",
                    "functions": ["loader_entry", "new_method"],
                    "classes": ["SettingsLoader", "UnknownLoader"],
                    "command_index": None,
                    "evidence": [
                        {"source": "output", "result_event_id": 8, "start_line": 1, "end_line": 2}
                    ],
                },
            ]
            if extracted
            else []
        }
    )
    query = json.loads(_valid_response("How default settings are loaded during startup"))
    generator = _Generator(
        raw_segments,
        raw_results,
        *(
            [
                _context_response(),
                json.dumps(
                    {
                        **query,
                        "task_index": 0,
                        "query_basis_event_ids": [],
                        "actions": [],
                        "findings": [],
                    }
                ),
            ]
            if extracted
            else []
        ),
    )

    batch = _mine_python(replace(case, events=events), generator, grounder, query_mode="sequential")

    assert batch.segment_event_ids == ((7, 8),)
    assert batch.compound_result_calls == 1
    prompt = generator.prompts[1]
    assert command in prompt
    assert "1:async def loader_entry():" in prompt
    assert not any(
        token in prompt
        for token in (
            "SIBLING_SENTINEL",
            "BASE_SENTINEL",
            "PATCH_SENTINEL",
            "Settings disagree",
            "Use loader_entry",
        )
    )
    assert batch.fallback_attempts == 0
    if extracted:
        assert batch.queries[0].answer == (
            CodeLocation("pkg/loader.py", ("loader_entry",), ("SettingsLoader",)),
        )
        assert batch.queries[0].usage_evidence[0].event_index == 10
    else:
        assert not batch.queries
        assert "no_task_gold" in batch.skip_reasons


def test_search_command_with_quoted_and_operator_stays_on_static_path(tmp_path: Path) -> None:
    case, grounder = _python_mining_case(tmp_path)
    events = list(case.events)
    events[7] = replace(events[7], tool_input="grep -n 'entry && defaults' pkg/loader.py")
    generator = _Generator(_python_segments(search_only=True), _fallback_rows([], []))
    batch = _mine_python(
        replace(case, events=tuple(events)), generator, grounder, query_mode="sequential"
    )
    assert batch.compound_result_calls == 0
    assert len(generator.prompts) == 2

"""Verify the TaskFlow join, run selection and response transport."""

import json
from collections import Counter

import pytest

from evaluation.models import CodeLocation
from evaluation.trace_search import (
    extract_trace_answer,
    find_search_episodes,
    parse_episode_candidates,
)

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")

_COMMIT = "a" * 40
_REV = {"traces": "trace-revision", "prompts": "prompt-revision", "pro_v1": "pro-revision"}
_PATCH = """diff --git a/pkg/config.py b/pkg/config.py
--- a/pkg/config.py
+++ b/pkg/config.py
@@ -1 +1 @@
-x = 0
+x = 1
diff --git a/pkg/new.py b/pkg/new.py
new file mode 100644
--- /dev/null
+++ b/pkg/new.py
diff --git a/tests/test_cfg.py b/tests/test_cfg.py
--- a/tests/test_cfg.py
+++ b/tests/test_cfg.py
"""


def _call(call_id, command):
    return {
        "type": "function_call",
        "name": "bash",
        "call_id": call_id,
        "arguments": json.dumps({"command": command}),
    }


def _result(call_id, file):
    return {
        "type": "function_call_output",
        "call_id": call_id,
        "output": "formatted output",
        "extra": {"raw_output": f"{file}:1:config", "returncode": 0},
    }


def _messages(*, searchable=True):
    return [
        {
            "role": "user",
            "content": (
                "<prompt_kind>issue_resolution</prompt_kind>\n<part_index>0</part_index>\n"
                "<typed_prompt_index>0</typed_prompt_index>\n\n"
                '"Config defaults are stale."\n\n## Requirements\n\n"Refresh defaults."'
                '\n\n## Interface\n\n"Keep startup API."\n\n\n'
                "Issue phase for this user message. Submit patch.txt."
            ),
        },
        {
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [
                        {"type": "output_text", "text": "I will look for startup defaults."}
                    ],
                },
                _call("one", "rg -n config pkg" if searchable else "pwd"),
                _call("two", "git grep -n config -- pkg" if searchable else "git status"),
            ]
        },
        _result("two", "pkg/other.py"),
        _result("one", "pkg/config.py"),
        {
            "output": [
                _call("submit", "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT && cat patch.txt")
            ]
        },
        {"role": "exit", "content": _PATCH, "extra": {"exit_status": "Submitted"}},
    ]


def _run(instance="issue-a", run=1, **overrides):
    return {
        "condition": "single_prompt",
        "model": "terra",
        "run": run,
        "instance_id": instance,
        "task_record_sha256": "prompt-hash",
        "resolved": True,
        "reward": 1.0,
        "status": "successful",
        "submission": _PATCH,
        "exit_status": "Submitted",
        "trial_name": f"{instance}-{run}",
        "messages": json.dumps(_messages()),
        **overrides,
    }


def _pro(instance, **overrides):
    return {
        "instance_id": instance,
        "repo": "org/repo",
        "repo_language": "python",
        "base_commit": _COMMIT,
        "patch": _PATCH,
        **overrides,
    }


def _load(tmp_path, traces, issues, *, prompts=None):
    from evaluation.trace_adapters.taskflow import iter_taskflow_cases

    paths = {name: tmp_path / f"{name}.parquet" for name in ("trace", "pro", "prompt")}
    pq.write_table(pa.Table.from_pylist(traces), paths["trace"])
    pq.write_table(pa.Table.from_pylist(issues), paths["pro"])
    pq.write_table(
        pa.Table.from_pylist(
            prompts
            or [
                {
                    "instance_id": row["instance_id"],
                    "record_sha256": "prompt-hash",
                    "phase_order_config": "single-prompt",
                }
                for row in issues
            ]
        ),
        paths["prompt"],
    )
    skipped = Counter()
    cases = list(
        iter_taskflow_cases(
            [paths["trace"]],
            pro_v1_path=paths["pro"],
            prompts_path=paths["prompt"],
            source_revisions=_REV,
            skip_reasons=skipped,
        )
    )
    return cases, skipped


def test_taskflow_accepts_only_joined_successful_python_runs(tmp_path):
    issues = [
        _pro("ISSUE-A"),
        _pro("not-python", repo_language="go"),
        _pro("missing-base", base_commit=None),
        _pro("bad-hash"),
        _pro("Collision"),
        _pro("COLLISION"),
        _pro("scored-zero"),
        _pro("failed"),
    ]
    traces = [
        _run(run=3),
        _run(run=2),
        _run(run=1, messages=json.dumps(_messages(searchable=False))),
        _run("not-python"),
        _run("missing-base"),
        _run("collision"),
        _run("bad-hash", task_record_sha256="mismatch"),
        _run("scored-zero", reward=0.0),
        _run("failed", status="error"),
        _run("missing-issue"),
    ]
    cases, skipped = _load(tmp_path, traces, issues)
    assert len(cases) == 1
    case = cases[0]
    assert case.instance_id == "ISSUE-A"
    assert case.base_commit == _COMMIT
    assert case.raw["provenance"]["source_revisions"] == _REV
    assert case.raw["provenance"]["trace_instance_id"] == "issue-a"
    assert case.raw["provenance"]["run"] == 2
    assert case.issue_statement == (
        "Config defaults are stale.\n\n## Requirements\n\nRefresh defaults."
        "\n\n## Interface\n\nKeep startup API."
    )
    assert skipped == {
        "no_early_search": 1,
        "non_python": 1,
        "missing_base_commit": 1,
        "ambiguous_pro_instance_id": 1,
        "prompt_hash_mismatch": 1,
        "unsuccessful_run": 2,
        "missing_pro_instance_id": 1,
        "duplicate_success": 1,
    }


def test_taskflow_binds_parallel_calls_and_keeps_search_before_submit(tmp_path):
    cases, skipped = _load(tmp_path, [_run()], [_pro("issue-a")])
    assert not skipped
    case = cases[0]
    episodes = find_search_episodes(case.events, case=case).episodes
    assert [episode.tool_call.id for episode in episodes] == ["one", "two"]
    assert [episode.result_events[0].tool_output for episode in episodes] == [
        "pkg/config.py:1:config",
        "pkg/other.py:1:config",
    ]
    assert parse_episode_candidates(episodes[0], case.repo, case=case)[0].file == "pkg/config.py"
    assert case.events[-1].role == "exit"
    assert case.events[-1].text == "Submitted"
    assert case.raw["submission"] == _PATCH
    assert case.answer == (CodeLocation("pkg/config.py", ()),)
    assert extract_trace_answer(case) == ()


def test_taskflow_selects_searches_before_source_edits(tmp_path):
    messages = _messages()
    messages[1]["output"] = [_call("one", "rg -n -- '->' pkg")]
    messages.pop(2)
    runs = []
    for run, name, args in (
        (1, "str_replace", {"path": "/app/pkg/config.py", "new_str": "updated"}),
        (2, "bash", {"command": 'python -c \'Path("pkg/config.py").write_text("updated")\''}),
    ):
        edit = {
            "output": [
                {
                    "type": "function_call",
                    "call_id": "edit",
                    "name": name,
                    "arguments": json.dumps(args),
                }
            ]
        }
        runs.append(_run(run=run, messages=json.dumps([messages[0], edit, *messages[1:]])))
    runs.append(_run(run=3, messages=json.dumps(messages)))
    cases, skipped = _load(tmp_path, runs, [_pro("issue-a")])
    assert [case.raw["provenance"]["run"] for case in cases] == [3]
    assert skipped == {"no_early_search": 2}


def test_taskflow_parallel_reads_ground_only_their_selected_results(tmp_path):
    from evaluation.function_grounding import FunctionGrounder
    from evaluation.models import SearchTaskSegment
    from evaluation.task_supervision import supervise_search_task

    messages = _messages()
    messages.insert(
        4,
        {
            "output": [
                _call("read-config", "sed -n '1,2p' pkg/config.py"),
                _call("read-other", "sed -n '1,2p' pkg/other.py"),
            ]
        },
    )
    source = {
        "config": "def load_config():\n    return 1\n",
        "other": "def load_other():\n    return 2\n",
    }
    (tmp_path / "pkg").mkdir()
    for name, content in source.items():
        (tmp_path / "pkg" / f"{name}.py").write_text(content)
    for index, name in enumerate(("other", "config"), start=5):
        result = _result(f"read-{name}", f"pkg/{name}.py")
        result["extra"]["raw_output"] = source[name]
        messages.insert(index, result)
    messages.insert(
        7,
        {
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [
                        {
                            "type": "output_text",
                            "text": (
                                "pkg/config.py uses load_config() for defaults. "
                                "pkg/other.py uses load_other() to load optional config."
                            ),
                        }
                    ],
                }
            ]
        },
    )
    cases, _ = _load(tmp_path, [_run(messages=json.dumps(messages))], [_pro("issue-a")])
    case = cases[0]
    ids = tuple(
        event.index
        for event in case.events
        if event.role in {"assistant", "tool"} and event.tool_call_id != "read-other"
    )
    answer = supervise_search_task(
        case,
        SearchTaskSegment(ids, "Find config default loading"),
        grounder=FunctionGrounder(tmp_path, language="python"),
    ).answer
    assert CodeLocation("pkg/config.py", ("load_config",)) in answer
    assert CodeLocation("pkg/other.py", ("load_other",)) not in answer


def test_taskflow_reference_gold_selects_production_paths_from_base_revision(tmp_path):
    moves = """diff --git a/pkg/old.py b/pkg/old.py
deleted file mode 100644
--- a/pkg/old.py
+++ /dev/null
diff --git a/pkg/before.py b/pkg/after.py
similarity index 100%
rename from pkg/before.py
rename to pkg/after.py
"""
    cases, _ = _load(tmp_path, [_run()], [_pro("issue-a", patch=_PATCH + moves)])
    assert [item.file for item in cases[0].answer] == [
        "pkg/config.py",
        "pkg/old.py",
        "pkg/before.py",
    ]


def test_taskflow_final_text_excludes_commentary_and_patch_payload(tmp_path):
    def message(phase, text):
        return {
            "type": "message",
            "role": "assistant",
            "phase": phase,
            "content": [{"type": "output_text", "text": text}],
        }

    messages = _messages()
    messages.insert(
        -1,
        {
            "output": [
                message("commentary", "I was inspecting pkg/config.py."),
                message("final", "Updated pkg/config.py to load defaults."),
            ],
        },
    )
    cases, _ = _load(tmp_path, [_run(messages=json.dumps(messages))], [_pro("issue-a")])
    finish = cases[0].events[-2]
    assert finish.tool_name == "finish"
    assert json.loads(finish.tool_input)["message"] == "Updated pkg/config.py to load defaults."

    messages[-2] = {"output": [message("final", "```diff\n" + _PATCH + "```")]}
    cases, _ = _load(tmp_path, [_run(messages=json.dumps(messages))], [_pro("issue-a")])
    assert all(event.tool_name != "finish" for event in cases[0].events)


def test_taskflow_preparation_round_trips_joined_cases(tmp_path):
    from evaluation.trace_adapters.taskflow import (
        iter_prepared_taskflow_cases,
        prepare_taskflow_traces,
    )

    expected, skipped = _load(tmp_path, [_run(run=2), _run(run=1)], [_pro("issue-a")])
    output = tmp_path / "prepared.jsonl"
    summary = prepare_taskflow_traces(
        [tmp_path / "trace.parquet"],
        pro_v1_path=tmp_path / "pro.parquet",
        prompts_path=tmp_path / "prompt.parquet",
        source_revisions=_REV,
        output_path=output,
    )
    assert summary == {"prepared_cases": 1, "input_skipped": dict(skipped)}
    row = json.loads(output.read_text())
    assert row["repo"] == "org/repo"
    assert row["base_commit"] == _COMMIT
    assert list(iter_prepared_taskflow_cases(output)) == expected

    row["base_commit"] = ""
    output.write_text(json.dumps(row) + "\n")
    with pytest.raises(ValueError, match=r"prepared.jsonl:1: .*base_commit"):
        list(iter_prepared_taskflow_cases(output))

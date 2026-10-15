"""Gold for a search task must be justified inside that selected task."""

from pathlib import Path

from evaluation.function_grounding import FunctionGrounder
from evaluation.models import CodeLocation, SearchTaskSegment, ToolCall, TraceCase, TraceEvent
from evaluation.task_supervision import supervise_search_task


def _grounder(root: Path) -> FunctionGrounder:
    file = root / "src/main/java/Foo.java"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(
        "public final class Foo {\n"
        "    public void alpha() {\n"
        "        int a = 1;\n"
        "    }\n"
        "    public void beta() {\n"
        "        int b = 2;\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    return FunctionGrounder(root)


def _case(events: tuple[TraceEvent, ...]) -> TraceCase:
    return TraceCase(
        "acme/project", "java", "issue", "trajectory", "Find pool behavior", None, events, {}
    )


def _search(index: int, output: str) -> tuple[TraceEvent, TraceEvent]:
    return (
        TraceEvent(index, "assistant", "", "rg", "rg behavior src/main/java"),
        TraceEvent(index + 1, "tool", "", "rg", tool_output=output),
    )


def _view(index: int, start: int, end: int) -> TraceEvent:
    return TraceEvent(
        index,
        "assistant",
        "",
        "view",
        f'{{"path":"src/main/java/Foo.java","view_range":[{start},{end}]}}',
    )


def test_task_merges_two_searches_into_one_file_and_function_gold(tmp_path: Path) -> None:
    events = (
        *_search(0, "src/main/java/Foo.java\nsrc/main/java/Unused.java"),
        _view(2, 2, 4),
        TraceEvent(3, "assistant", "src/main/java/Foo.java Foo.alpha matters."),
        *_search(4, "src/main/java/Foo.java\nsrc/main/java/Other.java"),
        _view(6, 5, 7),
        TraceEvent(7, "assistant", "src/main/java/Foo.java Foo.beta matters."),
    )

    task = supervise_search_task(
        _case(events),
        SearchTaskSegment(tuple(range(8)), "Locate Foo's relevant behavior"),
        grounder=_grounder(tmp_path),
    )

    assert task is not None
    assert task.answer == (CodeLocation("src/main/java/Foo.java", ("alpha", "beta")),)
    assert task.candidate_answers == (
        CodeLocation("src/main/java/Unused.java", ()),
        CodeLocation("src/main/java/Other.java", ()),
    )
    assert task.search_event_indices == (0, 4)
    assert task.result_event_indices == (1, 5)


def test_task_excludes_evidence_from_other_task(tmp_path: Path) -> None:
    events = (
        *_search(0, "src/main/java/Foo.java"),
        TraceEvent(2, "assistant", "Investigate another task."),
        _view(3, 2, 4),
        TraceEvent(4, "assistant", "src/main/java/Foo.java Foo.alpha matters."),
    )

    task = supervise_search_task(
        _case(events),
        SearchTaskSegment((0, 1), "Search without later use in this task"),
        grounder=_grounder(tmp_path),
    )

    assert task is None


def test_task_uses_global_latest_producer_when_middle_search_is_omitted(tmp_path: Path) -> None:
    events = (
        *_search(0, "src/main/java/Foo.java"),
        _view(2, 2, 4),
        *_search(3, "src/main/java/Foo.java"),
        TraceEvent(5, "assistant", "src/main/java/Foo.java Foo.alpha matters."),
    )

    task = supervise_search_task(
        _case(events),
        SearchTaskSegment((0, 1, 2, 5), "First search task"),
        grounder=_grounder(tmp_path),
    )

    assert task is not None
    assert task.answer == (CodeLocation("src/main/java/Foo.java", ()),)


def test_task_requires_read_and_confirmation_inside_segment(tmp_path: Path) -> None:
    events = (
        *_search(0, "src/main/java/Foo.java"),
        _view(2, 2, 4),
        TraceEvent(3, "assistant", "src/main/java/Foo.java Foo.alpha matters."),
        TraceEvent(
            4,
            "assistant",
            "",
            tool_calls=(
                ToolCall(
                    "finish",
                    "finish",
                    '{"message":"Changed src/main/java/Foo.java Foo.alpha."}',
                ),
            ),
        ),
    )
    grounder = _grounder(tmp_path)

    read_only = supervise_search_task(
        _case(events), SearchTaskSegment((0, 1, 2), "Read only"), grounder=grounder
    )
    confirm_only = supervise_search_task(
        _case(events), SearchTaskSegment((0, 1, 3), "Confirm only"), grounder=grounder
    )

    assert read_only is not None
    assert read_only.answer == (CodeLocation("src/main/java/Foo.java", ()),)
    assert confirm_only is not None
    assert confirm_only.answer == (CodeLocation("src/main/java/Foo.java", ()),)


def test_task_merges_confirmed_class_from_one_search_without_promoting_candidate(
    tmp_path: Path,
) -> None:
    events = (
        *_search(0, "src/main/java/Foo.java\nsrc/main/java/Unused.java"),
        _view(2, 1, 1),
        TraceEvent(3, "assistant", "Foo is responsible for this behavior."),
        *_search(4, "src/main/java/Foo.java"),
        _view(6, 2, 4),
        TraceEvent(7, "assistant", "Foo.alpha matters in src/main/java/Foo.java."),
    )

    task = supervise_search_task(
        _case(events),
        SearchTaskSegment(tuple(range(8)), "Find Foo behavior"),
        grounder=_grounder(tmp_path),
    )

    assert task is not None
    assert task.answer == (CodeLocation("src/main/java/Foo.java", ("alpha",), ("Foo",)),)
    assert task.candidate_answers == (CodeLocation("src/main/java/Unused.java", ()),)


def test_task_does_not_use_class_confirmation_outside_segment(tmp_path: Path) -> None:
    events = (
        *_search(0, "src/main/java/Foo.java"),
        _view(2, 1, 1),
        TraceEvent(3, "assistant", "src/main/java/Foo.java Foo controls this behavior."),
    )
    grounder = _grounder(tmp_path)

    read_only = supervise_search_task(
        _case(events), SearchTaskSegment((0, 1, 2), "Read Foo"), grounder=grounder
    )
    confirm_only = supervise_search_task(
        _case(events), SearchTaskSegment((0, 1, 3), "Mention Foo"), grounder=grounder
    )

    assert read_only is not None
    assert read_only.answer == (CodeLocation("src/main/java/Foo.java", ()),)
    assert confirm_only is not None
    assert confirm_only.answer == (CodeLocation("src/main/java/Foo.java", ()),)

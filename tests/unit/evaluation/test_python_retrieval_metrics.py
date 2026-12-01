"""Saved and runtime Python hits use the same owner identity at every cutoff."""

import json

import pytest

from codesense.search import Hit
from evaluation.retrieval_metrics import _is_test_file, _score
from scripts.evaluation import _hit_dict


def score(hits, *, file="main.py", functions=(), classes=()):
    return _score(
        hits,
        [{"file": file, "functions": list(functions), "classes": list(classes)}],
        (),
        include_test_files=False,
        metric_cutoffs=(1, 2),
    )[0]


def test_total_and_at_k_share_python_callable_identity_after_json():
    hits = [
        Hit(1, 1, "run", "method", "main.py", 1, 1, container="B"),
        Hit(2, 2, "run", "method", "main.py", 3, 0.5, container="A", qualified_name="A.run"),
    ]
    metrics = score(hits, functions=("A.run",))
    assert metrics["function_recall"] == 1
    assert metrics["at_k"]["1"]["function_recall"] == 0
    assert metrics["at_k"]["2"]["function_recall"] == 1
    assert (
        score(json.loads(json.dumps([_hit_dict(h) for h in hits])), functions=("A.run",)) == metrics
    )
    for key in ("query_plus_trace_answer",):
        assert metrics[key]["at_k"]["1"]["function_recall"] == 0


def test_nested_class_identity_is_shared_by_total_and_cutoff_metrics():
    hits = [
        {"file": "main.py", "kind": "class", "name": "Inner", "container": "Other"},
        {"file": "main.py", "kind": "class", "name": "Inner", "container": "Outer"},
    ]
    metrics = score(hits, classes=("Outer.Inner",))
    assert metrics["class_recall"] == 1
    assert metrics["at_k"]["1"]["class_recall"] == 0
    assert metrics["at_k"]["2"]["class_recall"] == 1


@pytest.mark.parametrize(
    "hit,expected",
    [
        ({"name": "run"}, 0),
        ({"name": "run", "container": "B"}, 0),
        ({"name": "A.run"}, 1),
        ({"name": "run", "qualified_name": "A.run"}, 1),
    ],
)
def test_legacy_missing_owner_does_not_guess_a_python_method(hit, expected):
    assert (
        score([{"file": "main.py", "kind": "method", **hit}], functions=("A.run",))[
            "function_recall"
        ]
        == expected
    )


def test_java_simple_name_scoring_is_unchanged():
    hit = {"file": "A.java", "kind": "method", "name": "run", "container": "B"}
    assert score([hit], file="A.java", functions=("A.run",))["function_recall"] == 1


@pytest.mark.parametrize("name", ["test.py", "test_flow.py", "flow_test.py", "conftest.py"])
def test_python_test_file_policy_matches_index_and_mining(name):
    from codesense.lang.python import PythonLanguage
    from evaluation.trace_search import is_production_source

    assert _is_test_file(name)
    assert not PythonLanguage().accepts_path(name)
    assert not is_production_source(name, "python")

"""Shared metrics must retain the trace evaluator's original scoring rules."""

from types import SimpleNamespace

import pytest


def test_mrr_separates_file_function_and_class_at_raw_positions() -> None:
    from evaluation.retrieval_metrics import score_query

    hits = [
        {"file": "X.java", "name": "run", "kind": "method"},
        {"file": "A.java", "name": "other", "kind": "method"},
        {"file": "A.java", "name": "A", "kind": "field"},
        {"file": "A.java", "name": "run", "kind": "method"},
        {"file": "A.java", "name": "A", "kind": "class"},
    ]
    metrics, _ = score_query(
        hits,
        [{"file": "A.java", "functions": ["run"], "classes": ["A"]}],
        [],
        trace_answers=[{"file": "X.java", "functions": ["run"]}],
        include_test_files=False,
        metric_cutoffs=(1, 2, 3, 4, 5, 10),
    )
    assert metrics["file_mrr"] == metrics["mrr"] == 0.5
    assert metrics["function_mrr"] == 0.25
    assert metrics["class_mrr"] == 0.2
    assert metrics["query_plus_trace_answer"]["file_mrr"] == 1
    assert metrics["query_plus_trace_answer"]["function_mrr"] == 1
    assert metrics["query_plus_trace_answer"]["class_mrr"] == 0.2
    for k, file_rr, func_rr, cls_rr in [
        (1, 0, 0, 0),
        (2, 0.5, 0, 0),
        (3, 0.5, 0, 0),
        (4, 0.5, 0.25, 0),
        (5, 0.5, 0.25, 0.2),
        (10, 0.5, 0.25, 0.2),
    ]:
        prefix = metrics["at_k"][str(k)]
        assert [prefix[key] for key in ("file_mrr", "function_mrr", "class_mrr")] == [
            file_rr,
            func_rr,
            cls_rr,
        ]


@pytest.mark.parametrize("hits", [[], [{"file": "A.py", "name": "run", "container": "Wrong"}]])
def test_mrr_undefined_gold_is_none_and_qualified_function_miss_is_zero(hits) -> None:
    from evaluation.retrieval_metrics import score_query

    metrics, _ = score_query(
        hits,
        [{"file": "A.py", "functions": ["Right.run"]}],
        [],
        include_test_files=False,
        metric_cutoffs=(5,),
    )
    assert metrics["function_mrr"] == metrics["at_k"]["5"]["function_mrr"] == 0
    assert metrics["class_mrr"] is metrics["at_k"]["5"]["class_mrr"] is None
    file_only, _ = score_query([], [{"file": "A"}], [], include_test_files=False)
    assert file_only["function_mrr"] is file_only["class_mrr"] is None


def test_at_k_preserves_raw_element_positions_and_augmented_gold() -> None:
    from evaluation.retrieval_metrics import score_query

    hits = [
        {"file": "A.java", "name": "run", "kind": "method", "rank": 9},
        {"file": "A.java", "name": "A", "kind": "class", "rank": 1},
        {"file": "B.java", "name": "work", "kind": "method", "rank": 4},
    ]
    gold = [{"file": "A.java", "classes": ["A"]}, {"file": "B.java", "functions": ["work"]}]
    metrics, _ = score_query(hits, gold, [], include_test_files=False, metric_cutoffs=(1, 2, 3, 5))
    for k, file_r, fn_r, cls_r in [(1, 0.5, 0, 0), (2, 0.5, 0, 1), (3, 1, 1, 1), (5, 1, 1, 1)]:
        assert metrics["at_k"][str(k)] == {
            "file_recall": file_r,
            "function_recall": fn_r,
            "class_recall": cls_r,
            "mrr": 1.0,
            "file_mrr": 1.0,
            "function_mrr": 1 / 3 if k >= 3 else 0,
            "class_mrr": 0.5 if k >= 2 else 0,
        }
    assert metrics["at_k"] == metrics["query_plus_trace_answer"]["at_k"]


def test_at_k_mrr_boundary_empty_hits_and_undefined_gold() -> None:
    from evaluation.retrieval_metrics import score_query

    metrics, _ = score_query(
        [{"file": "X"}, {"file": "X"}, {"file": "A"}],
        [{"file": "A"}],
        [],
        include_test_files=False,
        metric_cutoffs=(2, 3),
    )
    assert metrics["at_k"]["2"]["mrr"] == 0
    assert metrics["at_k"]["3"]["mrr"] == 1 / 3
    empty, _ = score_query([], [{"file": "A"}], [], include_test_files=False, metric_cutoffs=(1,))
    assert empty["at_k"]["1"] == {
        "file_recall": 0,
        "function_recall": None,
        "class_recall": None,
        "mrr": 0,
        "file_mrr": 0,
        "function_mrr": None,
        "class_mrr": None,
    }
    legacy, _ = score_query([], [{"file": "A"}], [], include_test_files=False)
    assert "at_k" not in legacy and "at_k" not in legacy["query_plus_trace_answer"]


def test_retrieval_stats_and_cutoffs_validate_budget() -> None:
    from evaluation.retrieval_metrics import normalise_metric_cutoffs, retrieval_stats

    assert normalise_metric_cutoffs((5, 1, 5), limit=5) == (1, 5)
    for value in [(True,), (1.2,), (0,), (-1,), (6,)]:
        with pytest.raises(ValueError):
            normalise_metric_cutoffs(value, limit=5)
    hits = [{"file": "A"}, {"file": "A"}, {"file": "B"}]
    assert retrieval_stats(hits, requested_limit=5, primary_count=1) == {
        "budget_unit": "code_element",
        "requested_limit": 5,
        "primary_returned_count": 1,
        "backfill_count": 2,
        "returned_count": 3,
        "unique_file_count": 2,
        "fill_ratio": 0.6,
        "underfilled": True,
    }
    for count in [-1, 4, True]:
        with pytest.raises(ValueError):
            retrieval_stats(hits, requested_limit=5, primary_count=count)
    with pytest.raises(ValueError):
        retrieval_stats(hits, requested_limit=2)


def test_shared_metrics_preserve_rank_class_and_candidate_semantics() -> None:
    from evaluation.retrieval_metrics import score_query

    hits = [
        SimpleNamespace(file="other.java", name="extra", kind="method"),
        SimpleNamespace(file="src/A.java", name="run", kind="method"),
        SimpleNamespace(file="src/A.java", name="A", kind="class"),
    ]
    metrics, labels = score_query(
        hits,
        [{"file": "src/A.java", "functions": ["run"], "classes": ["A"]}],
        [{"file": "other.java"}],
        include_test_files=False,
    )
    assert metrics["mrr"] == 0.5
    assert metrics["file_recall"] == 1.0
    assert metrics["function_recall"] == 1.0
    assert metrics["class_recall"] == 1.0
    assert labels == ["candidate_hit", "gold_hit", "gold_hit"]


def test_missing_symbol_gold_and_test_hits_keep_existing_meaning() -> None:
    from evaluation.retrieval_metrics import score_query

    metrics, _ = score_query(
        [SimpleNamespace(file="src/test/A.java", name="run", kind="method")],
        [{"file": "src/A.java", "functions": []}],
        [],
        include_test_files=False,
    )
    assert metrics["function_f1"] is None
    assert metrics["class_f1"] is None
    assert metrics["file_recall"] == 0.0
    assert metrics["observed_file_precision"] == 0.0

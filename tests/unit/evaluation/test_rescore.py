import json
from hashlib import sha256

import pytest

from tests.unit.evaluation.test_hit_identity import checkout, hit


def record(i, commit=""):
    return dict(
        query_id=str(i),
        repo="owner/demo",
        base_commit=commit,
        query="test",
        answer=[dict(file="a.py", functions=["Outer.Inner.f"])],
        provenance=dict(
            diagnostics=dict(leaked_symbol_names=[] if i == 1 else ["f"]), prod_dir_count=i + 1
        ),
    )


def case(row):
    return {
        **row,
        "evaluation": dict(query=row["query"], answer=row["answer"], routes={}, skipped=False),
    }


def test_slices():
    from evaluation.benchmark_slices import (
        BenchmarkMismatchError,
        classify_benchmark_slices,
        verify_case_matches_benchmark,
    )

    a = record(1)
    verify_case_matches_benchmark(case(a), a)
    for update in (dict(query="clean"), dict(answer=[]), dict(base_commit="other")):
        with pytest.raises(BenchmarkMismatchError):
            verify_case_matches_benchmark(case(a), {**a, **update})
    assert classify_benchmark_slices({"q": {}}) == {"overall": {"q"}}
    ss = classify_benchmark_slices({"1": a, "2": record(2)})
    assert len(ss) == 4 and ss["no_symbol_overlap_and_cross_directory"] == {"1"}


def test_batch(tmp_path):
    from evaluation.rescore import RescoreConfig, rescore_report, rescore_reports_batch

    repo = tmp_path / "repo"
    rev = checkout(repo)
    repo.rename(tmp_path / f"owner__demo__{rev}")
    rows = [record(i, rev) for i in range(3)]
    bench = tmp_path / "b.jsonl"
    bench.write_text("\n".join(map(json.dumps, rows[:2])))
    cfg = RescoreConfig((tmp_path,), benchmark_path=bench)
    paths = []
    for r in ("claude-search", "codegen"):
        cases = [case(row) for row in rows]
        for c in cases:
            base = r == "codegen"
            c["evaluation"]["routes"][r] = dict(
                hits=[hit(qualified_name="Outer.Inner.f") if base else hit()],
                metrics={"function_recall": float(base), "function_mrr": float(base)},
                agent_trace={"path": "raw/log"},
            )
        p = tmp_path / f"{r}.json"
        p.write_text(
            json.dumps(
                dict(
                    sample_ids=["0", "1", "2"],
                    raw_generation="raw",
                    benchmark_sha256="old",
                    config=dict(routes=[r], search_limit=20),
                    cases=cases,
                )
            )
        )
        paths.append(p)
    with pytest.raises(ValueError):
        rescore_report(report_path=p, output_path=p, config=cfg)
    before = [path.read_bytes() for path in paths]
    dest = tmp_path / "out"
    comparison = rescore_reports_batch(report_paths=paths, output_dir=dest, config=cfg)
    assert comparison["common_completed_query_ids"] == ["0", "1"]
    assert before == [path.read_bytes() for path in paths]
    for path in paths:
        r = path.stem
        doc = json.loads((dest / f"{r}.rescored.json").read_text())
        assert (
            doc["sample_ids"] == ["0", "1"]
            and doc["rescore_audit"]["original_benchmark_sha256"] == "old"
        )
        assert doc["benchmark_sha256"] == sha256(bench.read_bytes()).hexdigest()
        assert doc["rescore_audit"]["effective_benchmark_sha256"] == doc["benchmark_sha256"]
        result = doc["cases"][0]["evaluation"]["routes"][r]
        assert result["metrics"]["function_mrr"] == 1
        assert result["rescore_delta"]["function_recall"] == int(r == "claude-search")
        assert (dest / result["agent_trace"]["path"]).resolve() == tmp_path / "raw/log"
        assert (dest / doc["raw_generation"]).resolve() == tmp_path / "raw"


def test_malformed_benchmark_does_not_masquerade_as_matched():
    from evaluation.benchmark_slices import BenchmarkMismatchError, verify_case_matches_benchmark

    row = record(1)
    for key in ("query", "answer", "repo", "base_commit"):
        broken = row.copy()
        broken.pop(key)
        with pytest.raises(BenchmarkMismatchError, match=key):
            verify_case_matches_benchmark(case(row), broken)


def test_sources_needed_only_for_ast(tmp_path):
    from evaluation.hit_identity import RevisionMismatchError
    from evaluation.rescore import RescoreConfig, rescore_report

    path = tmp_path / "in.json"
    args = dict(report_path=path, output_path=tmp_path / "out.json", config=RescoreConfig(()))
    row = case(record(1, "a" * 40))
    result = dict(hits=[hit(file="a.java"), hit(qualified_name="Outer.Inner.f")], metrics={})
    row["evaluation"]["routes"]["codegen"] = result
    data = dict(cases=[row], config={"routes": ["codegen"]})
    path.write_text(json.dumps(data))
    assert rescore_report(**args)["summary"]["codegen"]["function_recall"] == 1
    result["primary"] = dict(hits=[hit()], metrics={})
    path.write_text(json.dumps(data))
    with pytest.raises(RevisionMismatchError):
        rescore_report(**args)


@pytest.mark.parametrize("labeled_pre", [True, False])
def test_rescore_counts_only_surviving_lexical_additions(tmp_path, labeled_pre):
    from evaluation.rescore import RescoreConfig, rescore_report

    row = case(record(1))
    old = [
        hit(qualified_name="Outer.Inner.f", source="codegen"),
        hit(file="b.py", source="lexical_backfill"),
        hit(file="c.py", source="lexical_backfill"),
    ]
    row["evaluation"]["routes"]["codegen"] = dict(
        hits=old[1:2],
        metrics={},
        retrieval_stats={"primary_returned_count": 1},
        supplementation={"accepted_count": 2},
        pre_rerank=dict(
            hits=old
            if labeled_pre
            else [{k: v for k, v in h.items() if k != "source"} for h in old],
            metrics={},
        ),
    )
    path = tmp_path / "input.json"
    path.write_text(json.dumps(dict(cases=[row], config={"routes": ["codegen"]})))
    result = rescore_report(
        report_path=path,
        output_path=tmp_path / "copy.json",
        config=RescoreConfig((), resolve_python_identities=False),
    )
    route = result["cases"][0]["evaluation"]["routes"]["codegen"]
    assert route["retrieval_stats"]["primary_returned_count"] == 0
    assert route["retrieval_stats"]["backfill_count"] == 1
    assert route["retrieval_stats"]["backfill_count_before_rerank"] == 2
    assert route["pre_rerank"]["retrieval_stats"]["backfill_count"] == 2
    assert result["summary"]["codegen"]["retrieval_stats"]["backfilled_queries"] == 1

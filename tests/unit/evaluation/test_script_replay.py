"""Offline replay uses saved scripts, real local indexes and public completion."""

import json
import os
import subprocess
import sys

import pytest

from tests.unit.test_index import make_index


@pytest.mark.parametrize(
    "overrides",
    [
        {"project_backward_decay": 1.0, "project_hub_fanout_pivot": 0.0},
        {"project_backward_decay": 0.85, "project_hub_fanout_pivot": 5.0},
    ],
)
def test_project_backward_and_project_hub_overrides_apply_to_replay_and_native_export(
    replay_input,
    tmp_path,
    overrides,
):
    from codesense import Index
    from evaluation.script_replay import export_debug_scripts, replay_evaluation

    report, indexes, data = replay_input
    index_dir = next(indexes.iterdir())
    index = Index.load(index_dir)
    index.payload["edges"].append(
        {
            "source_id": 2,
            "target_id": 1,
            "kind": "calls",
            "confidence": 1.0,
            "provenance": "fixture",
        }
    )
    index.save(index_dir)
    source = (
        'anchor = match("pooled", ctx)\n'
        "answer = project(only(anchor, where=lambda e: e.symbol_id == 1), ctx, "
        'edge="calls", direction="backward")\n'
    )
    for row in data["cases"][0]["evaluation"]["routes"].values():
        row["script"] = source
    report.write_text(json.dumps(data))
    from codesense.ql.operators import match, rank_score

    expected_score = (
        rank_score(match("pooled", index.to_context()), 1) * overrides["project_backward_decay"]
    )
    batch = replay_evaluation(report, indexes_dir=indexes, context_overrides=overrides)
    paths = export_debug_scripts(
        report,
        "trace:query:0",
        out_dir=tmp_path / "debug",
        indexes_dir=indexes,
        context_overrides=overrides,
    )
    for route, path in paths.items():
        process = subprocess.run(
            [sys.executable, str(path)], capture_output=True, text=True, check=True, timeout=10
        )
        native = json.loads(process.stdout)
        result = batch["cases"][0]["evaluation"]["routes"][route]
        assert [(h["symbol_id"], h["score"]) for h in native["hits"]] == [
            (h["symbol_id"], h["score"]) for h in result["hits"]
        ]
        assert native["metrics"] == result["metrics"]
        assert result["hits"] and result["actual_route"] == route
        assert result["hits"][0]["score"] == pytest.approx(expected_score)
    assert batch["config"]["context_overrides"] == overrides


@pytest.mark.parametrize(
    "key,value",
    [
        ("project_backward_decay", value)
        for value in (0, -0.1, 1.5, True, float("nan"), float("inf"))
    ]
    + [("project_hub_fanout_pivot", value) for value in (-1, False, float("nan"), float("inf"))],
)
def test_project_backward_and_project_hub_overrides_reject_invalid_values(key, value):
    from evaluation.script_replay import _validate_context_overrides

    with pytest.raises(ValueError, match=key):
        _validate_context_overrides({key: value})


@pytest.fixture
def replay_input(tmp_path):
    revision = "a" * 40
    index = make_index(project="owner/demo", commit=revision)
    index.payload["edges"].extend(
        {
            "source_id": sid,
            "target_id": 3,
            "kind": "in_file",
            "confidence": 1.0,
            "provenance": "fixture",
        }
        for sid in (1, 2)
    )
    indexes = tmp_path / "indexes"
    index.save(indexes / f"owner__demo__{revision}")
    source = (
        'unit = QueryUnit("q", satisfiers=(LexicalSatisfier(terms=(Term("buf"),)),))\n'
        'answer = top(only(eval_unit(unit, ctx), kind="method"), 20)\n'
    )
    case = {
        "query_id": "trace:query:0",
        "repo": "owner/demo",
        "base_commit": revision,
        "evaluation": {
            "query": "buf pooled",
            "answer": [{"file": "a/Pooled.java"}],
            "trace_answer": [],
            "candidate_answers": [],
            "routes": {
                route: {
                    "script": source,
                    "actual_route": route,
                    "route_fidelity": True,
                    "notes": [],
                    "metrics": {"file_recall": 1.0},
                    **(
                        {"understanding": {"status": "completed", "result": {"targets": ["file"]}}}
                        if route == "ultra-codegen"
                        else {}
                    ),
                }
                for route in ("codegen", "ultra-codegen")
            },
        },
    }
    report = tmp_path / "report.json"
    data = {
        "benchmark": "fixture.jsonl",
        "config": {
            "routes": ["codegen", "ultra-codegen"],
            "search_limit": 2,
            "metric_cutoffs": [1, 2],
            "include_test_files": False,
        },
        "cases": [case],
    }
    report.write_text(json.dumps(data))
    return report, indexes, data


def test_export_debug_scripts_generates_two_standalone_runnable_files(replay_input, tmp_path):
    from evaluation.script_replay import export_debug_scripts

    report, indexes, _ = replay_input
    scripts = export_debug_scripts(
        report, "trace:query:0", out_dir=tmp_path / "debug", indexes_dir=indexes
    )
    assert {path.name for path in scripts.values()} == {
        "codegen_replay.py",
        "ultra_codegen_replay.py",
    }
    for path in scripts.values():
        source = path.read_text()
        assert 'unit = QueryUnit("q"' in source and "exec(" not in source
        env = {key: value for key, value in os.environ.items() if key != "CODESENSE_API_KEY"}
        result = subprocess.run(
            [sys.executable, str(path)],
            cwd=tmp_path,
            env=env,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        value = json.loads(result.stdout)
        assert value["primary"]["metrics"]["file_recall"] == 1.0
        assert value["final"]["metrics"]["file_recall"] == 1.0
        assert "original_metrics" in value and "metric_delta" in value


@pytest.mark.parametrize(
    "effective,raw_targets,expected",
    [
        ([], ["file"], ()),
        (["file"], [], ("file",)),
        (["method", "constructor"], ["file"], ("method", "constructor")),
    ],
)
@pytest.mark.parametrize("failed", [False, True])
def test_finalize_replay_prefers_effective_targets_over_raw_result_targets(
    replay_input, tmp_path, effective, raw_targets, expected, failed
):
    from codesense.ql.operators import match
    from codesense.ql.script import ScriptError
    from evaluation.script_replay import (
        export_debug_scripts,
        finalize_replay,
        load_replay_context,
        replay_evaluation,
    )

    report, indexes, data = replay_input
    understanding = {
        "status": "completed",
        "result": {"targets": raw_targets},
        "effective_targets": effective,
        "target_adjustments": ["target corrected"],
    }
    saved = data["cases"][0]["evaluation"]["routes"]["ultra-codegen"]
    saved["understanding"] = understanding
    if failed:
        saved["script"] = "answer = 1 / 0"
    report.write_text(json.dumps(data))
    _, ctx, _ = load_replay_context("owner/demo", "a" * 40, indexes_dir=indexes)
    direct = finalize_replay(
        match("buf", ctx),
        ctx,
        query="buf pooled",
        route="ultra-codegen",
        understanding=understanding,
        limit=2,
        answer_gold=[],
        script_error=ScriptError("division by zero") if failed else None,
    )
    batch = replay_evaluation(report, indexes_dir=indexes)["cases"][0]["evaluation"]["routes"][
        "ultra-codegen"
    ]
    path = export_debug_scripts(
        report, "trace:query:0", out_dir=tmp_path / "effective", indexes_dir=indexes
    )["ultra-codegen"]
    process = subprocess.run(
        [sys.executable, str(path)], check=True, capture_output=True, text=True, timeout=10
    )
    native = json.loads(process.stdout)
    for result in (direct, batch, native):
        assert tuple(result["target"]) == expected
        assert result["hits"]
        assert all((hit["kind"] == "file") == (effective == ["file"]) for hit in result["hits"])
        assert result["actual_route"] == ("lexical" if failed else "ultra-codegen")


def test_finalize_replay_falls_back_to_raw_targets_for_legacy_reports(replay_input):
    from codesense.ql.operators import match
    from evaluation.script_replay import finalize_replay, load_replay_context

    _, indexes, _ = replay_input
    _, ctx, _ = load_replay_context("owner/demo", "a" * 40, indexes_dir=indexes)
    result = finalize_replay(
        match("buf", ctx),
        ctx,
        query="buf pooled",
        route="ultra-codegen",
        understanding={"status": "completed", "result": {"targets": ["file"]}},
        limit=2,
        answer_gold=[],
    )
    assert result["target"] == ("file",) and [hit["kind"] for hit in result["hits"]] == ["file"]


def test_replay_accepts_stage_b_context_overrides_and_rejects_invalid_values(
    replay_input, tmp_path
):
    from evaluation.script_replay import export_debug_scripts, replay_evaluation

    report, indexes, _ = replay_input
    overrides = {
        "cohere_boost": 0.6,
        "dedup_cross_unit_terms": False,
        "dedup_within_unit_terms": False,
        "low_priority_kind_weight": 1.0,
    }
    replay = replay_evaluation(report, indexes_dir=indexes, context_overrides=overrides)
    assert replay["config"]["context_overrides"] == overrides
    for invalid in (
        {"cohere_boost": -1},
        {"cohere_boost": True},
        {"low_priority_kind_weight": 2},
        {"dedup_cross_unit_terms": 1},
        {"dedup_within_unit_terms": 1},
        {"cohere_mutual_seeds": "yes"},
        {"cohere_mutual_seeds": False},
        {"judge": None},
    ):
        with pytest.raises(ValueError):
            replay_evaluation(report, indexes_dir=indexes, context_overrides=invalid)
        with pytest.raises(ValueError):
            export_debug_scripts(
                report,
                "trace:query:0",
                out_dir=tmp_path / "invalid",
                indexes_dir=indexes,
                context_overrides=invalid,
            )


def test_online_batch_replay_and_exported_script_match_under_non_default_overrides(
    replay_input, tmp_path, monkeypatch
):
    from dataclasses import replace

    from codesense.search import search
    from evaluation.script_replay import export_debug_scripts, replay_evaluation
    from tests.unit.test_search import brief_understanding

    report, indexes, data = replay_input
    index = make_index(project="owner/demo", commit="a" * 40)
    index.payload = {
        "symbols": [
            {
                "symbol_id": i,
                "name": "combine" if i == 22 else f"v{i}",
                "kind": "function" if i == 22 else "variable",
                "file": "A.py",
                "span": [i, i],
                "language": "python",
            }
            for i in range(1, 1001)
        ],
        "postings": {
            "dup": [{"symbol_id": i, "field": "name", "tf": 1} for i in range(1, 22)],
            "alpha": [{"symbol_id": 22, "field": "name", "tf": 1}],
            "beta": [{"symbol_id": 22, "field": "name", "tf": 1}],
        },
        "edges": [],
        "declaration_count": 1000,
    }
    index.save(indexes / ("owner__demo__" + "a" * 40))
    source = (
        'a=match("dup",weight=1)\nb=match("dup",weight=1)\n'
        'c=match(["alpha","ALPHA","beta"])\nanswer=top(a|b|c,20)'
    )
    evaluation = data["cases"][0]["evaluation"]
    evaluation.update(query="dup alpha beta", answer=[{"file": "A.py", "functions": ["combine"]}])
    data["config"].update(search_limit=20, metric_cutoffs=[1, 5, 10, 20])
    for route in ("codegen", "ultra-codegen"):
        evaluation["routes"][route]["script"] = source
    evaluation["routes"]["ultra-codegen"]["understanding"] = {
        "status": "completed",
        "result": {"targets": ["file"]},
        "effective_targets": [],
    }
    report.write_text(json.dumps(data))
    monkeypatch.setattr("codesense.llm.ScriptGenerator.generate", lambda *a, **k: source)
    monkeypatch.setattr(
        "codesense.llm.RetrievalBriefExtractor.extract", lambda *a, **k: brief_understanding()
    )
    variants = [
        {
            "cohere_boost": 0.25,
            "dedup_cross_unit_terms": True,
            "low_priority_kind_weight": 0.4,
            "dedup_within_unit_terms": True,
        },
        {
            "cohere_boost": 0.6,
            "dedup_cross_unit_terms": False,
            "low_priority_kind_weight": 1.0,
            "dedup_within_unit_terms": False,
        },
    ]
    for number, overrides in enumerate(variants):
        replay = replay_evaluation(report, indexes_dir=indexes, context_overrides=overrides)
        paths = export_debug_scripts(
            report,
            "trace:query:0",
            out_dir=tmp_path / f"policy{number}",
            indexes_dir=indexes,
            context_overrides=overrides,
        )
        for route in ("codegen", "ultra-codegen"):
            online = search(
                evaluation["query"],
                replace(index.to_context(), **overrides),
                route=route,
                llm=object(),
                trace=False,
                limit=20,
            )
            assert online.route == route and (online.hits[0].symbol_id == 22) == (number == 0)
            process = subprocess.run(
                [sys.executable, str(paths[route])],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            native = json.loads(process.stdout)
            batch = replay["cases"][0]["evaluation"]["routes"][route]
            expected = [(hit.symbol_id, hit.score) for hit in online.hits]
            assert [(h["symbol_id"], h["score"]) for h in batch["hits"]] == expected
            assert [(h["symbol_id"], h["score"]) for h in native["hits"]] == expected
            assert native["metrics"] == batch["metrics"]


@pytest.mark.parametrize("route", ["codegen", "ultra-codegen"])
def test_export_supports_a_report_containing_only_one_script_route(replay_input, tmp_path, route):
    from evaluation.script_replay import export_debug_scripts

    report, indexes, data = replay_input
    results = data["cases"][0]["evaluation"]["routes"]
    data["cases"][0]["evaluation"]["routes"] = {route: results[route]}
    data["config"]["routes"] = [route]
    report.write_text(json.dumps(data))
    paths = export_debug_scripts(
        report, "trace:query:0", out_dir=tmp_path / "single", indexes_dir=indexes
    )
    assert set(paths) == {route}
    raw = subprocess.run(
        [sys.executable, str(paths[route])], check=True, capture_output=True, text=True, timeout=10
    )
    assert json.loads(raw.stdout)["actual_route"] == route


def test_replay_supports_retrieval_brief_records_and_probe_failure_does_not_mark_brief_failed(
    replay_input, tmp_path
):
    from evaluation.script_replay import export_debug_scripts, replay_evaluation
    from tests.unit.test_search import brief_understanding

    report, indexes, data = replay_input
    record = {
        "schema": "retrieval_brief:1",
        "status": "completed",
        "probe_status": "failed",
        "probe_error": "unavailable",
        "probe": None,
        "effective_targets": [],
        "result": brief_understanding(target="file").model_dump(mode="json"),
    }
    data["cases"][0]["evaluation"]["routes"]["ultra-codegen"]["understanding"] = record
    report.write_text(json.dumps(data))
    replay = replay_evaluation(report, indexes_dir=indexes)
    route = replay["cases"][0]["evaluation"]["routes"]["ultra-codegen"]
    assert route["actual_route"] == "ultra-codegen" and route["target"] == ()
    path = export_debug_scripts(
        report, "trace:query:0", out_dir=tmp_path / "brief", indexes_dir=indexes
    )["ultra-codegen"]
    native = json.loads(
        subprocess.run(
            [sys.executable, str(path)], capture_output=True, text=True, check=True
        ).stdout
    )
    assert native["actual_route"] == "ultra-codegen" and native["target"] == []
    assert native["understanding"]["probe_status"] == "failed"


def test_successful_online_probe_persists_and_replays_with_native_export(
    replay_input, tmp_path, monkeypatch
):
    from codesense.search import search
    from evaluation.script_replay import (
        export_debug_scripts,
        load_replay_context,
        replay_evaluation,
    )
    from tests.unit.test_search import brief_understanding

    report, indexes, data = replay_input
    _, ctx, _ = load_replay_context("owner/demo", "a" * 40, indexes_dir=indexes)
    brief = brief_understanding()
    brief.concepts[0].terms[0].value = "buf"
    saved = data["cases"][0]["evaluation"]["routes"]["ultra-codegen"]
    monkeypatch.setattr("codesense.llm.ScriptGenerator.generate", lambda *a, **k: saved["script"])
    online = search(
        "buf pooled",
        ctx,
        route="ultra-codegen",
        llm=object(),
        precomputed_brief=brief,
        limit=2,
        trace=False,
    )
    assert online.understanding["probe_status"] == "completed"
    assert not online.understanding["probe"]["zero_hits"]
    saved.update(script=online.script, understanding=online.understanding)
    report.write_text(json.dumps(data))
    replay = replay_evaluation(report, indexes_dir=indexes)
    result = replay["cases"][0]["evaluation"]["routes"]["ultra-codegen"]
    assert result["actual_route"] == "ultra-codegen"
    assert (
        result["understanding"]["probe"]
        == json.loads(report.read_text())["cases"][0]["evaluation"]["routes"]["ultra-codegen"][
            "understanding"
        ]["probe"]
    )
    assert [(h["symbol_id"], h["score"]) for h in result["hits"]] == [
        (h.symbol_id, h.score) for h in online.hits
    ]
    native_path = export_debug_scripts(
        report, "trace:query:0", out_dir=tmp_path / "success", indexes_dir=indexes
    )["ultra-codegen"]
    native = json.loads(
        subprocess.run(
            [sys.executable, str(native_path)], capture_output=True, text=True, check=True
        ).stdout
    )
    assert native["actual_route"] == "ultra-codegen"
    assert native["understanding"]["probe"]["zero_hits"] is False


def test_export_rejects_queries_without_script_routes_before_loading_an_index(
    replay_input, tmp_path
):
    from evaluation.script_replay import export_debug_scripts

    report, _, data = replay_input
    data["cases"][0]["evaluation"]["routes"] = {"planned": {"script": "not restricted QL"}}
    report.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="no codegen routes"):
        export_debug_scripts(
            report, "trace:query:0", out_dir=tmp_path / "empty", indexes_dir=tmp_path / "missing"
        )
    assert not (tmp_path / "empty").exists()


@pytest.mark.parametrize("limit,accepted,verified", [(1, 0, None), (2, 1, False)])
def test_replay_reports_supplementation_using_evaluation_contract(
    replay_input, limit, accepted, verified
):
    from evaluation.script_replay import replay_evaluation

    report, indexes, data = replay_input
    data["config"].update(search_limit=limit, metric_cutoffs=[limit])
    report.write_text(json.dumps(data))
    result = replay_evaluation(report, indexes_dir=indexes)
    route = result["cases"][0]["evaluation"]["routes"]["codegen"]
    assert route["supplementation"]["accepted_count"] == accepted
    assert route["supplementation"]["relation_verified"] is verified
    assert route["retrieval_stats"]["backfill_count"] == accepted


def test_export_marks_degraded_script_explicitly(replay_input, tmp_path):
    from evaluation.script_replay import export_debug_scripts, replay_evaluation

    report, indexes, data = replay_input
    result = data["cases"][0]["evaluation"]["routes"]["codegen"]
    result.update(script="answer = 1 / 0", actual_route="lexical", route_fidelity=False)
    report.write_text(json.dumps(data))
    files = export_debug_scripts(
        report, "trace:query:0", out_dir=tmp_path / "debug", indexes_dir=indexes
    )
    assert "historical failed script" in files["codegen"].read_text().lower()
    replay = replay_evaluation(report, indexes_dir=indexes)
    route = replay["cases"][0]["evaluation"]["routes"]["codegen"]
    assert route["actual_route"] == route["original_actual_route"] == "lexical"
    assert route["route_fidelity"] is False and route["replay_diagnostic"]
    assert route["metrics"]["file_recall"] == 1.0 and "primary" not in route
    assert replay["summary"]["codegen"]["replay_failures"]["runtime"] == 1
    assert replay["summary"]["codegen"]["original_degraded"] == 1


def test_replay_evaluation_preserves_full_search_contract_without_llm(replay_input, monkeypatch):
    from evaluation.script_replay import replay_evaluation

    def unexpected(*args, **kwargs):
        pytest.fail("replay must not request a model or build an index")

    monkeypatch.setattr("codesense.llm.ScriptGenerator.generate", unexpected)
    monkeypatch.setattr("codesense.llm.QueryUnderstanding.understand", unexpected)
    monkeypatch.setattr("codesense.project.Project.build", unexpected)
    report, indexes, _ = replay_input
    replay = replay_evaluation(report, indexes_dir=indexes)
    routes = replay["cases"][0]["evaluation"]["routes"]
    assert routes["codegen"]["retrieval_stats"]["backfill_count"] == 1
    assert [h["kind"] for h in routes["ultra-codegen"]["hits"]] == ["file"]
    assert routes["ultra-codegen"]["understanding"]["result"]["targets"] == ["file"]
    assert routes["codegen"]["index_fingerprint"]["commit"] == "a" * 40
    assert "source_scope.policy_version" in routes["codegen"]["index_fingerprint"]
    assert replay["summary"]["codegen"]["completed"] == 1
    assert replay["summary"]["codegen"]["primary"]["queries"] == 1
    with pytest.raises(ValueError, match="codegen"):
        replay_evaluation(report, indexes_dir=indexes, routes=("planned",))


def test_replay_rejects_missing_index_and_revision_mismatch(replay_input, tmp_path):
    from evaluation.script_replay import load_replay_context

    _, indexes, _ = replay_input
    with pytest.raises(FileNotFoundError):
        load_replay_context("owner/demo", "b" * 40, indexes_dir=indexes)
    meta = indexes / ("owner__demo__" + "a" * 40) / "meta.json"
    data = json.loads(meta.read_text())
    data["commit"] = "wrong"
    meta.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="commit"):
        load_replay_context("owner/demo", "a" * 40, indexes_dir=indexes)


def test_batch_reports_missing_cache_without_building_it(replay_input, tmp_path):
    from evaluation.script_replay import replay_evaluation

    report, _, _ = replay_input
    result = replay_evaluation(report, indexes_dir=tmp_path / "absent")
    route = result["cases"][0]["evaluation"]["routes"]["codegen"]
    assert "FileNotFoundError" in route["error"]
    assert route["original_actual_route"] == "codegen" and "metrics" not in route


def test_replay_ablation_cannot_override_io_or_judge_dependencies(replay_input):
    from evaluation.script_replay import replay_evaluation

    report, indexes, _ = replay_input
    with pytest.raises(ValueError, match="overrides"):
        replay_evaluation(report, indexes_dir=indexes, context_overrides={"judge": object()})


def test_native_export_can_report_an_absent_script(replay_input, tmp_path):
    from evaluation.script_replay import export_debug_scripts

    report, indexes, data = replay_input
    result = data["cases"][0]["evaluation"]["routes"]["codegen"]
    result.update(script="", actual_route="lexical", route_fidelity=False)
    report.write_text(json.dumps(data))
    path = export_debug_scripts(
        report, "trace:query:0", out_dir=tmp_path / "debug", indexes_dir=indexes
    )["codegen"]
    output = subprocess.run([sys.executable, str(path)], capture_output=True, text=True, check=True)
    assert "no saved script" in json.loads(output.stdout)["replay_diagnostic"]


def test_replay_infers_target_from_full_answer_before_candidate_cap(replay_input):
    from dataclasses import replace

    from codesense.ql import Element, Evidence, Frag, UnitHit
    from codesense.ql.store import InMemorySymbolStore
    from evaluation.script_replay import finalize_replay, load_replay_context

    _, indexes, _ = replay_input
    _, ctx, _ = load_replay_context("owner/demo", "a" * 40, indexes_dir=indexes)
    elements = {
        sid: Element(sid, str(sid), "file" if sid <= 20 else "method", "A.java", (1, 2))
        for sid in range(1, 22)
    }
    ctx = replace(ctx, symbols=InMemorySymbolStore(elements.values()))
    answer = Frag(
        nodes=elements,
        evidence={
            sid: Evidence((UnitHit("q", "lexical", "q", score=1 / sid),)) for sid in elements
        },
    )
    result = finalize_replay(
        answer,
        ctx,
        query="logic",
        route="codegen",
        understanding=None,
        limit=20,
        pool_margin=0,
        answer_gold=[],
    )
    assert result["target"] == () and result["primary"]["hits"] == []


def test_ultra_understanding_failure_replays_as_successful_plain_codegen(replay_input, tmp_path):
    from evaluation.script_replay import export_debug_scripts, replay_evaluation

    report, indexes, data = replay_input
    saved = data["cases"][0]["evaluation"]["routes"]["ultra-codegen"]
    saved.update(
        actual_route="codegen",
        route_fidelity=False,
        understanding={"status": "failed", "result": None, "error": "model failed"},
    )
    report.write_text(json.dumps(data))
    result = replay_evaluation(report, indexes_dir=indexes)
    route = result["cases"][0]["evaluation"]["routes"]["ultra-codegen"]
    assert route["actual_route"] == "codegen" and route["route_fidelity"] is False
    assert route["artifact_kind"] == "successful_script" and "primary" in route
    assert all(h["source"] == "codegen" for h in route["primary"]["hits"] if "source" in h)
    source = export_debug_scripts(
        report, "trace:query:0", out_dir=tmp_path / "debug", indexes_dir=indexes
    )["ultra-codegen"].read_text()
    assert "Historical failed script" not in source
    assert "successful codegen" in source


def test_missing_script_preserves_original_exception_without_quality_metrics(replay_input):
    from evaluation.script_replay import replay_evaluation

    report, indexes, data = replay_input
    data["cases"][0]["evaluation"]["routes"]["codegen"] = {
        "error": "RuntimeError: project unavailable",
        "hits": [],
        "route_fidelity": False,
    }
    report.write_text(json.dumps(data))
    result = replay_evaluation(report, indexes_dir=indexes)
    route = result["cases"][0]["evaluation"]["routes"]["codegen"]
    assert "metrics" not in route and "primary" not in route and "error" in route
    assert route["original_error"] == "RuntimeError: project unavailable"
    assert result["summary"]["codegen"]["completed"] == 0


def test_batch_releases_context_between_groups_and_preserves_query_order(replay_input, monkeypatch):
    import gc
    import weakref
    from copy import deepcopy

    import evaluation.script_replay as module

    report, indexes, data = replay_input
    make_index(project="other/demo", commit="a" * 40).save(indexes / ("other__demo__" + "a" * 40))
    second, third = deepcopy(data["cases"][0]), deepcopy(data["cases"][0])
    second.update(query_id="second", repo="other/demo")
    third.update(query_id="third")
    data["cases"].extend([second, third])
    report.write_text(json.dumps(data))
    original, retained, loads = module.load_replay_context, [], []

    def load(*args, **kwargs):
        gc.collect()
        assert not any(ref() is not None for ref in retained)
        result = original(*args, **kwargs)
        retained.extend([weakref.ref(result[0]), weakref.ref(result[1].postings)])
        loads.append(args[0])
        return result

    monkeypatch.setattr(module, "load_replay_context", load)
    result = module.replay_evaluation(report, indexes_dir=indexes)
    assert loads == ["owner/demo", "other/demo"]
    assert [c["query_id"] for c in result["cases"]] == ["trace:query:0", "second", "third"]


@pytest.mark.parametrize(
    "source,kind", [("return match('buf')", "syntax"), ("answer = 1/0", "runtime")]
)
def test_native_and_batch_preserve_script_error_kind(replay_input, tmp_path, source, kind):
    from evaluation.script_replay import export_debug_scripts, replay_evaluation

    report, indexes, data = replay_input
    data["cases"][0]["evaluation"]["routes"]["codegen"]["script"] = source
    report.write_text(json.dumps(data))
    path = export_debug_scripts(
        report, "trace:query:0", out_dir=tmp_path / "debug", indexes_dir=indexes
    )["codegen"]
    raw = subprocess.run([sys.executable, str(path)], check=True, capture_output=True, text=True)
    native = json.loads(raw.stdout)
    batch = replay_evaluation(report, indexes_dir=indexes)["cases"][0]["evaluation"]["routes"][
        "codegen"
    ]
    assert native["script_error_kind"] == batch["script_error_kind"] == kind


def test_finalize_default_cutoffs_follow_requested_limit(replay_input):
    from codesense.ql.operators import match
    from evaluation.script_replay import finalize_replay, load_replay_context

    _, indexes, _ = replay_input
    _, ctx, _ = load_replay_context("owner/demo", "a" * 40, indexes_dir=indexes)
    result = finalize_replay(
        match("buf", ctx),
        ctx,
        query="buf",
        route="codegen",
        understanding=None,
        limit=2,
        answer_gold=[],
    )
    assert result["actual_route"] == "codegen"


def test_native_framework_context_survives_script_rebinding(replay_input, tmp_path):
    from evaluation.script_replay import export_debug_scripts

    report, indexes, data = replay_input
    data["cases"][0]["evaluation"]["routes"]["codegen"]["script"] = (
        'answer = match("buf")\nctx = None'
    )
    report.write_text(json.dumps(data))
    path = export_debug_scripts(
        report, "trace:query:0", out_dir=tmp_path / "debug", indexes_dir=indexes
    )["codegen"]
    raw = subprocess.run([sys.executable, str(path)], check=True, capture_output=True, text=True)
    result = json.loads(raw.stdout)
    assert result["metrics"]["file_recall"] == 1.0
    assert result["supplementation"]["error"] is None


def test_replay_shared_pipeline(monkeypatch):
    import importlib

    from evaluation.script_replay import finalize_replay
    from tests.unit.ql.test_expansion_and_rerank import _build_expansion_fixture

    ctx, frag = _build_expansion_fixture()
    mod = importlib.import_module("codesense.search")
    monkeypatch.setattr(mod, "_codegen", lambda *a, **k: (frag, "", [], ()))
    for k in (3, 6, 25):
        kw = dict(query="example", route="codegen", limit=k, pool_margin=5)
        online = mod.search(ctx=ctx, llm=object(), trace=False, **kw)
        result = finalize_replay(
            frag, ctx, understanding=None, answer_gold=[], return_bundle=True, **kw
        )
        bundle = result["deterministic_bundle"]
        assert tuple(online.hits) == bundle.final_hits
        assert len(bundle.rerank_pool_ids) <= k + 5
        assert bundle.expanded.rollup_added_ids and bundle.expanded.cluster_added_ids


def test_large_script_limit():
    from evaluation.script_replay import finalize_replay
    from tests.unit.test_search import make_file_target_context, scored_frag

    ctx = make_file_target_context(())
    result = finalize_replay(
        scored_frag(ctx, [0.5] * 50),
        ctx,
        query="q",
        route="codegen",
        understanding=None,
        limit=20,
        answer_gold=[],
        return_bundle=True,
    )
    assert len(result["s1b_frag"]) == 35


def test_judge_parity_unsupported(replay_input):
    from evaluation.script_replay import replay_evaluation

    path, indexes, data = replay_input
    data["cases"][0]["evaluation"]["routes"]["codegen"]["notes"] = [
        "intent fallback (tail) judged 15 candidates, kept 3"
    ]
    path.write_text(json.dumps(data))
    row = replay_evaluation(path, indexes_dir=indexes)["cases"][0]["evaluation"]["routes"][
        "codegen"
    ]
    assert row["parity_unsupported_reason"] == "historical_llm_judge_unpersisted"

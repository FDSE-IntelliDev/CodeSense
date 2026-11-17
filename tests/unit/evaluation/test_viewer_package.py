"""Evaluation reports share one package; benchmark viewing stays independent."""

import importlib.util
import subprocess
import sys
from pathlib import Path


def test_evaluation_root_keeps_unified_and_independent_query_entries():
    root = Path(__file__).resolve().parents[3] / "evaluation"
    assert sorted(path.name for path in root.glob("*viewer*.py")) == [
        "evaluation_viewer.py",
        "query_viewer.py",
    ]
    assert not (root / "live_results.py").exists()


def test_viewer_package_exposes_live_offline_and_comparison_apis():
    assert importlib.util.find_spec("evaluation.viewer") is not None
    from evaluation.viewer import (
        LiveEvaluationViewer,
        LiveResultStore,
        ReportCatalog,
        UnifiedEvaluationViewer,
        read_comparison_reports,
        read_evaluation_report,
        start_comparison_viewer,
        start_evaluation_viewer,
    )

    assert all(
        callable(value)
        for value in (
            LiveEvaluationViewer,
            LiveResultStore,
            ReportCatalog,
            UnifiedEvaluationViewer,
            read_comparison_reports,
            read_evaluation_report,
            start_comparison_viewer,
            start_evaluation_viewer,
        )
    )


def test_benchmark_viewer_keeps_independent_repository_relative_default():
    assert importlib.util.find_spec("evaluation.query_viewer") is not None
    from evaluation.query_viewer import INPUT, QueryFileViewer

    root = Path(__file__).resolve().parents[3]
    assert root / "outputs" / "open_swe_traces" / "codesense-task-query.jsonl" == INPUT
    assert callable(QueryFileViewer.start)


def test_root_entry_only_passes_startup_parameters(monkeypatch):
    assert importlib.util.find_spec("evaluation.viewer") is not None
    from evaluation import evaluation_viewer

    calls = []
    monkeypatch.setattr(evaluation_viewer, "serve", lambda **args: calls.append(args) or 0)
    assert evaluation_viewer.main() == 0
    assert calls == [{"roots": evaluation_viewer.ROOTS, "port": evaluation_viewer.PORT}]


def test_query_script_loads_directly_without_repo_on_python_path(tmp_path):
    script = Path(__file__).resolve().parents[3] / "evaluation" / "query_viewer.py"
    assert script.is_file()
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import runpy; "
            "import sys; module=runpy.run_path(sys.argv[1], run_name='query_probe'); "
            "assert callable(module['main'])",
            str(script),
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout == "" and result.stderr == ""

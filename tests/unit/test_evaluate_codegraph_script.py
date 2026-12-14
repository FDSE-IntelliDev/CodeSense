"""The manual entry forwards edited constants and has no import-time effects."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/evaluate_codegraph.py"


def _load():
    spec = importlib.util.spec_from_file_location("codegraph_debug_script", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_manual_parameters_resolve_against_repo_not_cwd(tmp_path, monkeypatch) -> None:
    import evaluation.codegraph.runner as runner_module

    module = _load()
    module.__file__ = str(tmp_path / "scripts/evaluate_codegraph.py")
    module.BENCHMARK = "queries.jsonl"
    module.CODEGRAPH_BIN = "my-codegraph"
    module.CODEGRAPH_VERSION = "1.2.3"
    module.SEARCH_LIMIT = 7
    module.METRIC_CUTOFFS = (1, 5)
    module.QUERY_LIMIT = 3
    module.QUERY_TIMEOUT = 4
    module.INDEX_TIMEOUT = 5
    module.PROJECTS_DIR = "evaluation/projects"
    module.OUTPUT = "evaluation/codegraph/outputs/debug/custom.json"
    observed = {}

    class Runner:
        def __init__(self, adapter, manager, **kwargs):
            observed.update(
                kwargs,
                executable=adapter.executable,
                timeout=adapter.query_timeout,
                projects=manager.projects_dir,
            )

        def run(self, benchmark, output_dir, *, report_name):
            observed.update(benchmark=benchmark, output=output_dir / report_name)
            return output_dir / report_name

    monkeypatch.setattr(runner_module, "CodeGraphRunner", Runner)
    monkeypatch.chdir(tmp_path.parent)
    assert module.main() == 0
    assert observed["limit"] == 7
    assert observed["metric_cutoffs"] == (1, 5)
    assert observed["query_limit"] == 3
    assert observed["executable"] == "my-codegraph"
    assert observed["timeout"] == 4
    assert observed["benchmark"] == tmp_path / "queries.jsonl"
    assert observed["projects"] == tmp_path / "evaluation/projects"
    assert observed["output"] == tmp_path / "evaluation/codegraph/outputs/debug/custom.json"


def test_empty_manual_version_fails_without_invoking_cli() -> None:
    module = _load()
    module.CODEGRAPH_VERSION = ""
    with pytest.raises(ValueError, match="CODEGRAPH_VERSION"):
        module.main()


def test_user_home_paths_expand_before_repository_resolution(tmp_path, monkeypatch) -> None:
    import evaluation.codegraph.runner as runner_module

    module = _load()
    monkeypatch.setenv("HOME", str(tmp_path))
    module.BENCHMARK = "~/queries.jsonl"
    module.OUTPUT = "evaluation/codegraph/outputs/codegraph-evaluation.json"
    observed = {}

    class Runner:
        def __init__(self, *args, **kwargs):
            pass

        def run(self, benchmark, output, *, report_name):
            observed["benchmark"] = benchmark
            observed["output"] = output / report_name
            return output / report_name

    monkeypatch.setattr(runner_module, "CodeGraphRunner", Runner)
    module.main()
    assert observed["benchmark"] == tmp_path / "queries.jsonl"
    assert (
        observed["output"]
        == SCRIPT.parents[1] / "evaluation/codegraph/outputs/codegraph-evaluation.json"
    )


def test_defaults_isolate_historical_raw_evidence():
    module = _load()
    legacy = Path("evaluation/codegraph/outputs")
    assert len({legacy, Path(module.OUTPUT).parent, Path(module.ALIGNED_OUTPUT).parent}) == 3

"""Manual entry values must reach baseline objects before any agent or download."""

import importlib.util
from pathlib import Path

import pytest


def load_script():
    path = Path(__file__).resolve().parents[2] / "scripts/evaluate_claude.py"
    spec = importlib.util.spec_from_file_location("claude_entry", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_default_provider_model_and_budget_are_injected(tmp_path, monkeypatch):
    from evaluation.claude.runner import ClaudeRunner

    module = load_script()
    # Output names are manually editable experiment settings; isolate this
    # provider/budget test while still checking path injection.
    monkeypatch.setattr(module, "OUTPUT", str(tmp_path / "report.json"))
    monkeypatch.setenv("CODESENSE_API_KEY", "fixture-secret")
    observed = {}

    def run(self, benchmark, output):
        observed.update(
            model=self.adapter.invocation.model,
            url=self.adapter.invocation.base_url,
            limit=self.limit,
            cutoffs=self.metric_cutoffs,
            projects=self.projects.projects_dir,
            output=output,
            benchmark=benchmark,
        )
        return output

    monkeypatch.setattr(ClaudeRunner, "run", run)
    monkeypatch.chdir(tmp_path)
    assert module.main() == 0
    assert observed["model"] == "qwen3.7-plus"
    assert observed["url"] == "https://dashscope.aliyuncs.com/apps/anthropic"
    assert observed["limit"] == 20
    assert observed["cutoffs"] == (1, 5, 10, 20)
    assert str(observed["projects"]).endswith("/evaluation/claude/projects")
    assert observed["output"] == tmp_path / "report.json"


def test_manual_values_are_forwarded_from_any_working_directory(tmp_path, monkeypatch):
    from evaluation.claude.runner import ClaudeRunner

    module = load_script()
    values = {
        "BENCHMARK": "custom-queries.jsonl",
        "BASE_URL": "https://gateway.example/anthropic",
        "CLAUDE_BIN": "custom-claude",
        "CLAUDE_VERSION": "9.8.7",
        "PROJECTS_DIR": "evaluation/claude/projects/custom",
        "OUTPUT": "evaluation/claude/outputs/custom/report.json",
        "QUERY_TIMEOUT": 17.0,
        "PREPARE_TIMEOUT": 23.0,
        "LOCK_TIMEOUT": 7.0,
        "MAX_TURNS": 19,
        "SEARCH_LIMIT": 7,
        "METRIC_CUTOFFS": (1, 5),
        "QUERY_LIMIT": 3,
        "INCLUDE_TEST_FILES": True,
        "SAVE_AGENT_TRACE": False,
    }
    for name, value in values.items():
        monkeypatch.setattr(module, name, value)
    monkeypatch.setenv("CODESENSE_API_KEY", "fixture-secret")
    monkeypatch.chdir(tmp_path)
    observed = {}

    def run(self, benchmark, output):
        observed.update(
            BENCHMARK=benchmark,
            OUTPUT=output,
            BASE_URL=self.adapter.invocation.base_url,
            CLAUDE_BIN=self.adapter.invocation.executable,
            CLAUDE_VERSION=self.adapter.expected_version,
            PROJECTS_DIR=self.projects.projects_dir,
            QUERY_TIMEOUT=self.adapter.query_timeout,
            PREPARE_TIMEOUT=self.projects.prepare_timeout,
            LOCK_TIMEOUT=self.projects.lock_timeout,
            MAX_TURNS=self.adapter.invocation.max_turns,
            SEARCH_LIMIT=self.limit,
            METRIC_CUTOFFS=self.metric_cutoffs,
            QUERY_LIMIT=self.query_limit,
            INCLUDE_TEST_FILES=self.include_test_files,
            SAVE_AGENT_TRACE=self.adapter.invocation.save_agent_trace,
        )
        assert self.projects.include_test_files is self.include_test_files
        return output

    monkeypatch.setattr(ClaudeRunner, "run", run)
    assert module.main() == 0
    root = Path(module.__file__).resolve().parents[1]
    for name in ("BENCHMARK", "OUTPUT", "PROJECTS_DIR"):
        values[name] = root / values[name]
    assert observed == values


@pytest.mark.parametrize(
    ("name", "value"),
    [("BASE_URL", ""), ("SEARCH_LIMIT", 99), ("CLAUDE_VERSION", ""), ("MODEL", "other")],
)
def test_invalid_manual_value_fails_before_io(monkeypatch, name, value):
    from evaluation.claude.runner import ClaudeRunner

    module = load_script()
    monkeypatch.setenv("CODESENSE_API_KEY", "fixture-secret")
    monkeypatch.setattr(module, name, value)

    def unexpected_run(*args, **kwargs):
        pytest.fail("invalid parameters must fail before running the benchmark")

    monkeypatch.setattr(ClaudeRunner, "run", unexpected_run)
    with pytest.raises(ValueError):
        module.main()


def test_missing_key_fails_before_io(monkeypatch):
    module = load_script()
    monkeypatch.delenv("CODESENSE_API_KEY", raising=False)
    with pytest.raises(ValueError, match="CODESENSE_API_KEY"):
        module.main()

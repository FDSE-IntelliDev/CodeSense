"""The validation entry point cannot overwrite benchmark or snapshot inputs."""

import importlib
from dataclasses import dataclass

import pytest


def test_report_created_during_validation_cannot_be_overwritten(tmp_path, monkeypatch):
    script = importlib.import_module("scripts.validate_python_adapter")
    validation = importlib.import_module("evaluation.python_adapter_validation")
    output = tmp_path / "report.json"

    @dataclass
    class Result:
        checked_snapshots: int = 1
        checked_files: int = 1
        checked_symbols: int = 1
        passed: bool = True

    def validate(*args):
        output.write_text("other completed report")
        return Result()

    monkeypatch.setattr(validation, "validate_python_benchmark", validate)
    monkeypatch.setattr(script, "OUTPUT", str(output))
    with pytest.raises(FileExistsError):
        script.main()
    assert output.read_text() == "other completed report"


@pytest.mark.parametrize("destination", ["benchmark", "snapshot"])
def test_validation_output_cannot_overwrite_inputs(tmp_path, monkeypatch, destination):
    script = importlib.import_module("scripts.validate_python_adapter")
    benchmark = tmp_path / "queries.jsonl"
    benchmark.write_text("preserve input")
    projects = tmp_path / "projects"
    projects.mkdir()
    output = benchmark if destination == "benchmark" else projects / "result.json"
    monkeypatch.setattr(script, "BENCHMARK", str(benchmark))
    monkeypatch.setattr(script, "PROJECTS_DIR", str(projects))
    monkeypatch.setattr(script, "OUTPUT", str(output))
    with pytest.raises(ValueError):
        script.main()
    assert benchmark.read_text() == "preserve input"
    assert not (projects / "result.json").exists()

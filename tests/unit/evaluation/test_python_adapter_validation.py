"""The offline validator checks source and checkout evidence, not directory naming."""

import json
from dataclasses import replace

import pytest

from codesense.lang.python import PythonLanguage

pytestmark = pytest.mark.slow


def test_empty_benchmark_cannot_claim_success(tmp_path, monkeypatch):
    from evaluation import python_adapter_validation as validation

    benchmark = tmp_path / "empty.jsonl"
    benchmark.write_text("")
    monkeypatch.setattr(validation, "_git_read", lambda *args: "")
    assert not validation.validate_python_benchmark(benchmark, tmp_path / "projects").passed


def fixture(tmp_path, monkeypatch, *, missing=False, wrong_head=False):
    from evaluation import python_adapter_validation as validation

    commit = "a" * 40
    projects = tmp_path / "projects"
    snapshot = projects / f"owner__repo__{commit}"
    snapshot.mkdir(parents=True)
    if not missing:
        (snapshot / "main.py").write_text("class A:\n def run(self):\n  return 1\n")
    benchmark = tmp_path / "queries.jsonl"
    record = {
        "repo": "owner/repo",
        "base_commit": commit,
        "answer": [{"file": "main.py", "functions": ["A.run"], "classes": ["A"]}],
    }
    benchmark.write_text(json.dumps(record) + "\n" + json.dumps(record) + "\n")

    def git(root, *args):
        if args == ("rev-parse", "HEAD"):
            return "b" * 40 if wrong_head and root == snapshot else commit
        return ""

    monkeypatch.setattr(validation, "_git_read", git)
    return validation, benchmark, projects


def test_valid_gold_is_scanned_once_and_matches_ast(tmp_path, monkeypatch):
    validation, benchmark, projects = fixture(tmp_path, monkeypatch)
    scans = []
    original = PythonLanguage.scan_file

    def scan(self, source, *, path):
        scans.append(path)
        return original(self, source, path=path)

    monkeypatch.setattr(PythonLanguage, "scan_file", scan)
    result = validation.validate_python_benchmark(benchmark, projects)
    assert result.passed
    assert (result.checked_snapshots, result.checked_files, result.checked_symbols) == (1, 1, 2)
    assert scans == ["main.py"]
    assert result.identity.benchmark_sha256


@pytest.mark.parametrize(
    "missing,wrong_head,code", [(True, False, "file_missing"), (False, True, "wrong_commit")]
)
def test_missing_file_and_wrong_head_fail_validation(
    tmp_path, monkeypatch, missing, wrong_head, code
):
    validation, benchmark, projects = fixture(
        tmp_path, monkeypatch, missing=missing, wrong_head=wrong_head
    )
    result = validation.validate_python_benchmark(benchmark, projects)
    assert not result.passed
    assert any(issue.code == code for issue in result.failures)


def test_wrong_owner_is_reported_even_when_qualified_name_matches(tmp_path, monkeypatch):
    validation, benchmark, projects = fixture(tmp_path, monkeypatch)
    original = PythonLanguage.scan_file

    def scan(self, source, *, path):
        result = original(self, source, path=path)
        return replace(
            result,
            declarations=tuple(
                replace(d, container="Wrong") if d.kind == "method" else d
                for d in result.declarations
            ),
        )

    monkeypatch.setattr(PythonLanguage, "scan_file", scan)
    result = validation.validate_python_benchmark(benchmark, projects)
    assert not result.passed
    assert result.owner_span_mismatches[0].code == "owner_mismatch"


def test_missing_snapshot_never_triggers_checkout_or_download(tmp_path, monkeypatch):
    validation, benchmark, projects = fixture(tmp_path, monkeypatch)
    record = json.loads(benchmark.read_text().splitlines()[0])
    record["base_commit"] = "c" * 40
    benchmark.write_text(json.dumps(record) + "\n")
    result = validation.validate_python_benchmark(benchmark, projects)
    assert not result.passed
    assert result.failures[0].code == "snapshot_missing"

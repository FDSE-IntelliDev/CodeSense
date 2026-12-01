"""Batch language requirements reach the first cache open, including later gold sources."""

import json
from types import SimpleNamespace

import pytest

from tests.unit.test_evaluation_script import _load_script


def test_requirements_are_grouped_by_selected_repo_and_commit():
    from evaluation.index_capabilities import required_languages_by_key

    records = [
        {"repo": " owner/repo ", "base_commit": "one", "answer": [{"file": "A.java"}]},
        {"repo": "owner/repo", "base_commit": "one", "trace_answer": [{"file": "b.py"}]},
        {"repo": "owner/repo", "base_commit": "two", "candidate_answers": [{"file": "c.py"}]},
    ]
    assert required_languages_by_key(records) == {
        ("owner/repo", "one"): ("java", "python"),
        ("owner/repo", "two"): ("python",),
    }


@pytest.mark.parametrize(
    "languages,version,required,rebuild",
    [
        ("java", (), ("python",), True),
        ("python", (("python", "old"),), ("python",), True),
        ("python", (("python", "new"),), ("python",), False),
        ("java", (), ("java",), False),
    ],
)
def test_cache_reuse_requires_language_and_current_adapter_version(
    tmp_path, monkeypatch, languages, version, required, rebuild
):
    module = _load_script()
    directory = tmp_path / "indexes" / "owner__repo"
    directory.mkdir(parents=True)
    (directory / "meta.json").write_text("{}")
    old = SimpleNamespace(
        index=SimpleNamespace(
            meta=SimpleNamespace(commit="", language=languages, parser_versions=version)
        )
    )
    built = object()
    calls = []
    monkeypatch.setattr(
        module,
        "adapter_versions",
        lambda names: (("python", "new"),) if "python" in names else (),
        raising=False,
    )

    class FakeProject:
        @classmethod
        def open(cls, *args, **kwargs):
            return old

        @classmethod
        def build(cls, *args, **kwargs):
            calls.append(kwargs)
            return built

    monkeypatch.setattr(module, "Project", FakeProject)
    actual = module._open_project(
        "owner/repo", tmp_path, tmp_path / "indexes", None, required_languages=required
    )
    assert actual is (built if rebuild else old)
    assert len(calls) == int(rebuild)


@pytest.mark.parametrize("limit", [0, 1])
def test_main_java_first_python_later_aggregates_before_first_open(tmp_path, monkeypatch, limit):
    module = _load_script()
    root = tmp_path / "repo"
    root.mkdir()
    (root / "A.java").write_text("class A {}")
    (root / "b.py").write_text("def run(): pass")
    benchmark, output = tmp_path / "queries.jsonl", tmp_path / "report.json"
    records = [
        {
            "query_id": str(i),
            "repo": "owner/repo",
            "query": "find code",
            "answer": [{"file": "A.java"}],
            "candidate_answers": [] if not i else [{"file": "b.py"}],
        }
        for i in range(2)
    ]
    benchmark.write_text("\n".join(json.dumps(record) for record in records) + "\n")
    opened = []

    class Project:
        def search(self, query, **kwargs):
            return SimpleNamespace(route="lexical", hits=[], notes=[], elapsed=0.0)

    def open_project(*args, **kwargs):
        opened.append(kwargs.get("required_languages"))
        return Project()

    for name, value in {
        "BENCHMARK": str(benchmark),
        "OUTPUT": str(output),
        "ROUTES": ("lexical",),
        "PROJECT_PATHS": {"owner/repo": str(root)},
        "RUN_ONLY": False,
        "START_FROM": False,
        "QUERY_LIMIT": limit,
    }.items():
        monkeypatch.setattr(module, name, value)
    monkeypatch.setattr(module, "_llm", lambda: None)
    monkeypatch.setattr(module, "_start_viewer", lambda meta: None)
    monkeypatch.setattr(module, "_open_project", open_project)
    assert module.main() == 0
    assert opened == [("java", "python")]

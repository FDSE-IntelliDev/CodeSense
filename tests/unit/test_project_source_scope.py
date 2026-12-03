"""Project and CLI preserve scope diagnostics without changing search semantics."""

from dataclasses import asdict
from types import SimpleNamespace

import pytest

from codesense.cli import _parser, main
from codesense.project import Project
from codesense.source.models import SourceDiagnostic, SourcePolicy, SourceReport
from tests.unit.test_search import make_searchable_index


def test_cli_scope_parameters_reach_project(tmp_path, monkeypatch):
    seen = {}

    def build(root, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(describe=lambda: "indexed")

    monkeypatch.setattr(Project, "build", build)
    assert (
        main(
            [
                "init",
                str(tmp_path),
                "--submodules",
                "local",
                "--include",
                "vendor/lib/",
                "--exclude",
                "scratch/",
                "--source-timeout",
                "17",
            ]
        )
        == 0
    )
    policy = seen["source_policy"]
    assert (policy.submodules, policy.include, policy.exclude, policy.prepare_timeout) == (
        "local",
        ("vendor/lib/",),
        ("scratch/",),
        17,
    )


def test_invalid_cli_policy_returns_parameter_error(tmp_path):
    for value in ("0", "nan", "inf"):
        assert main(["init", str(tmp_path), "--source-timeout", value]) == 2


def test_default_cli_values_come_from_policy():
    args = _parser().parse_args(["init"])
    assert args.submodules == SourcePolicy().submodules


@pytest.mark.parametrize("version", [None, "source-scope:1", "source-scope:2"])
def test_scope_versions_survive_reload_without_relabeling(tmp_path, version):
    index = make_searchable_index()
    if version is not None:
        index.payload["source_scope"] = asdict(SourceReport(policy_version=version))
    else:
        index.payload.pop("source_scope", None)
    index.save(tmp_path)
    reloaded = Project.open(tmp_path).index
    if version is None:
        assert "source_scope" not in reloaded.payload
    else:
        assert reloaded.payload["source_scope"]["policy_version"] == version


def test_gap_warning_survives_reload_and_empty_hits(tmp_path, monkeypatch):
    index = make_searchable_index()
    baseline = Project(index).search("alloc", route="lexical", trace=False)
    index.payload["source_scope"] = asdict(
        SourceReport(
            diagnostics=(
                SourceDiagnostic(
                    "vendor/infogami", "fetch", "network_unreachable", "fetch failed", True
                ),
            )
        )
    )
    index.save(tmp_path)
    monkeypatch.setattr(
        "codesense.source.git.GitClient.run",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("query must not call git")),
    )
    project = Project.open(tmp_path)
    result = project.search("alloc", route="lexical", trace=False)
    assert [(h.name, h.score) for h in result.hits] == [(h.name, h.score) for h in baseline.hits]
    assert any("vendor/infogami" in note and "network_unreachable" in note for note in result.notes)
    empty = project.search("zzzzz-not-found", route="lexical", trace=False)
    assert not empty.hits
    assert "network_unreachable" in empty.explain()


def test_info_old_and_new_scope_report(tmp_path, capsys):
    index = make_searchable_index()
    index.save(tmp_path)
    assert main(["info", "--index", str(tmp_path)]) == 0
    assert "scope" in capsys.readouterr().out
    index.payload["source_scope"] = asdict(SourceReport(selected_files=3))
    index.save(tmp_path)
    assert main(["info", "--index", str(tmp_path)]) == 0
    assert "3 files" in capsys.readouterr().out


@pytest.mark.parametrize("alias", [False, True])
def test_project_normalizes_relative_output_and_excludes_it(tmp_path, monkeypatch, alias):
    from codesense.indexing.pipeline import BuildResult, Stats

    seen = {}

    def build(root, **kwargs):
        seen.update(kwargs)
        return BuildResult(
            payload=make_searchable_index().payload, stats=Stats(languages=("java",))
        )

    monkeypatch.setattr("codesense.indexing.pipeline.build_index", build)
    monkeypatch.setattr(
        "codesense.indexing.grounding.ground_vocabulary_result",
        lambda *a, **k: SimpleNamespace(table={}, profile="lexical", status="ready", reason=""),
    )
    monkeypatch.chdir(tmp_path)
    output = "artifacts"
    if alias:
        (tmp_path / "artifacts").mkdir()
        (tmp_path / "alias").symlink_to(tmp_path / "artifacts", target_is_directory=True)
        output = "alias"
    Project.build(
        tmp_path,
        index_dir=output,
        verbose=False,
        source_policy=SourcePolicy(submodules="local"),
    )
    assert seen["excluded_roots"] == (tmp_path / "artifacts",)


@pytest.mark.parametrize("output_kind", ["ancestor", "source"])
def test_output_ancestor_or_source_does_not_exclude_all_source(tmp_path, output_kind, monkeypatch):
    from codesense.lang import LanguageRegistry
    from tests.unit.lang.test_registry import ToyLanguage

    registry = LanguageRegistry()
    registry.register(ToyLanguage())
    monkeypatch.setattr("codesense.lang.LANGUAGES", registry)
    root = tmp_path / "app"
    root.mkdir()
    (root / "main.toy").write_text("application\n")
    output = tmp_path if output_kind == "ancestor" else root
    project = Project.build(
        root, index_dir=output, source_policy=SourcePolicy(submodules="local"), verbose=False
    )
    assert project.index.meta.files == 1
    assert project.index.payload["source_scope"]["selected_files"] == 1

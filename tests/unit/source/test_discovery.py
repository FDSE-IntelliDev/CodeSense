"""Filesystem inventory works without Git and respects traversal-only directories."""

from pathlib import Path

import pytest

from codesense.lang.java import JavaLanguage
from codesense.lang.paths import accepts_python_path
from codesense.lang.python import PythonLanguage
from codesense.source.discovery import discover_sources, source_spec
from codesense.source.models import SourcePolicy
from codesense.text.corpus import source_files


def write(root, path, text="source"):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)


def inventory(root, **kwargs):
    return discover_sources(
        root,
        tuple(map(source_spec, (PythonLanguage(), JavaLanguage()))),
        policy=SourcePolicy(submodules="local"),
        **kwargs,
    )


def paths(result):
    return {file.path for file in result.files}


def test_no_git_vendor_reinclusion_and_shared_defaults(tmp_path):
    for path in ("main.py", "vendor/lib.py", "vendor/.venv/a.py", "vendor/J.java"):
        write(tmp_path, path)
    assert paths(inventory(tmp_path)) == {"main.py"}
    write(tmp_path, ".gitignore", "!vendor/\n")
    assert paths(inventory(tmp_path)) == {"main.py", "vendor/lib.py", "vendor/J.java"}
    assert not accepts_python_path("vendor/lib.py")


def test_traversal_only_directory_never_reads_internal_ignore(tmp_path, monkeypatch):
    for path in ("vendor/infogami/main.py", "vendor/other/hidden.py"):
        write(tmp_path, path)
    write(tmp_path, ".gitignore", "vendor/*\n!vendor/infogami/\n")
    write(tmp_path, "vendor/.gitignore", "!other/\n")
    write(tmp_path, "vendor/infogami/.gitignore", "main.py\n")
    original = Path.read_text

    def read(path, *args, **kwargs):
        assert path != tmp_path / "vendor/.gitignore"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    assert paths(inventory(tmp_path)) == set()


def test_ansible_single_leaf_exception(tmp_path):
    write(tmp_path, "lib/ansible/_vendor/__init__.py")
    write(tmp_path, "lib/ansible/_vendor/hidden.py")
    write(tmp_path, ".gitignore", "lib/ansible/_vendor/*\n!lib/ansible/_vendor/__init__.py\n")
    assert paths(inventory(tmp_path)) == {"lib/ansible/_vendor/__init__.py"}


def test_leaf_pattern_preserves_pruning(tmp_path):
    write(tmp_path, ".gitignore", "!*.py\n")
    write(tmp_path, "vendor/a.py")
    write(tmp_path, ".venv/a.py")
    assert not inventory(tmp_path).files


def test_legacy_globs_keep_rglob_recursion_and_deduplicate(tmp_path):
    class Legacy:
        name = "legacy"
        file_globs = ("pkg/*.py", "pkg/**/*.py")
        skip_parts = ()

    for path in ("pkg/a.py", "outer/pkg/b.py", "pkg/deep/c.py", "root.py"):
        write(tmp_path, path)
    result = discover_sources(tmp_path, (source_spec(Legacy()),), policy=SourcePolicy())
    assert [file.path for file in result.files] == ["outer/pkg/b.py", "pkg/a.py", "pkg/deep/c.py"]


def test_excluded_output_and_symlink_boundaries(tmp_path):
    write(tmp_path, "main.py")
    write(tmp_path, "artifacts/a.py")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.py"
    outside.write_text("outside")
    (tmp_path / "link.py").symlink_to(outside)
    assert paths(inventory(tmp_path, excluded_roots=(tmp_path / "artifacts",))) == {"main.py"}


def test_language_specific_example_is_not_global(tmp_path):
    write(tmp_path, "example/core.py")
    write(tmp_path, "example/Core.java")
    assert paths(inventory(tmp_path)) == {"example/core.py"}


def test_relative_parent_names_and_standalone_compatibility(tmp_path):
    root = tmp_path / "tests/vendor/project"
    root.mkdir(parents=True)
    write(root, "main.py")
    assert list(source_files(root, PythonLanguage())) == [root / "main.py"]


def test_unsupported_files_have_explicit_exclusion_counts(tmp_path):
    write(tmp_path, "client.js")
    result = inventory(tmp_path)
    assert not result.files
    assert dict(result.report.excluded_counts)["file:unsupported_language"] == 1


def test_bad_symlink_does_not_abort_sibling_source_scan(tmp_path):
    (tmp_path / "loop.py").symlink_to("loop.py")
    write(tmp_path, "main.py")
    result = inventory(tmp_path)
    assert paths(result) == {"main.py"}
    assert any(d.path == "loop.py" and d.code == "read_failed" for d in result.report.diagnostics)


@pytest.mark.parametrize("has_content", [False, True])
def test_standalone_discovery_reports_mismatch_without_rule_pollution(tmp_path, has_content):
    from .conftest import git

    git(tmp_path, "init")
    write(tmp_path, ".gitignore", "!vendor/\n")
    write(tmp_path, "vendor/dep/.git", "broken")
    if has_content:
        write(tmp_path, "vendor/dep/core.py")
    result = inventory(tmp_path)
    notes = [d for d in result.report.diagnostics if d.path == "vendor/dep"]
    assert len(notes) == 1
    assert notes[0].code == "git_context_mismatch"
    assert notes[0].is_gap == (not has_content)
    assert ("vendor/dep/core.py" in paths(result)) == has_content


def test_all_languages_reject_records_real_reason(tmp_path):
    write(tmp_path, "example/Core.java")
    result = discover_sources(tmp_path, (source_spec(JavaLanguage()),), policy=SourcePolicy())
    counts = dict(result.report.excluded_counts)
    assert counts.get("directory:language_filter") == 1
    assert "directory:selected" not in counts


@pytest.mark.parametrize("entry", ["scope", "discovery", "prepare"])
def test_empty_specs_fail_before_side_effects(tmp_path, monkeypatch, entry):
    from codesense.source.git import GitClient
    from codesense.source.prepare import prepare_sources
    from codesense.source.scope import SourceScope

    def forbidden(*args, **kwargs):
        pytest.fail("empty language selection caused a side effect")

    monkeypatch.setattr(GitClient, "run", forbidden)
    monkeypatch.setattr("os.scandir", forbidden)
    with pytest.raises(ValueError, match="source specs"):
        if entry == "scope":
            SourceScope(tmp_path, (), SourcePolicy())
        elif entry == "discovery":
            discover_sources(tmp_path, (), policy=SourcePolicy())
        else:
            prepare_sources(tmp_path, (), policy=SourcePolicy())

"""Consistent source discovery and evaluation path classification."""

from codesense.lang.paths import is_test_source
from codesense.lang.python import PythonLanguage
from codesense.text.corpus import source_files
from evaluation.trace_search import is_production_source
from tests.unit.lang.test_registry import ToyLanguage


def test_python_test_names_and_venv_are_excluded(tmp_path):
    excluded = (
        "test_widget.py",
        "widget_test.py",
        "test.py",
        "conftest.py",
        "tests/helper.py",
        ".venv/lib/helper.py",
        "venv/lib/helper.py",
        "build/generated.py",
        "__pycache__/helper.py",
        "vendor/helper.py",
    )
    production = ("contest.py", "latest.py", "pkg/handler.py")
    for relative in (*excluded, *production):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    assert (
        tuple(
            path.relative_to(tmp_path).as_posix()
            for path in source_files(tmp_path, PythonLanguage())
        )
        == production
    )
    assert all(not is_production_source(path, "python") for path in excluded)
    assert all(is_production_source(path, "python") for path in production)
    assert all(is_test_source(path) for path in excluded[:5])


def test_relative_path_filter_does_not_inspect_parent_tmp_dir_names(tmp_path):
    root = tmp_path / "tests" / "vendor" / "checkout"
    root.mkdir(parents=True)
    (root / "production.py").touch()
    assert list(source_files(root, PythonLanguage())) == [root / "production.py"]


def test_java_file_filtering_is_unchanged():
    for path in ("src/test/pkg/Foo.java", "Test/Widget.java", "pkg/WidgetTest.java"):
        assert is_test_source(path)
        assert not is_production_source(path, "java")
    assert is_test_source("pkg/Contest.java")  # Legacy scoring lowercases the whole path.
    assert is_production_source("pkg/Contest.java", "java")
    assert not is_production_source("pkg/WidgetIT.java", "java")
    assert not is_test_source("pkg/Widget.java")
    assert is_production_source("pkg/Widget.java", "java")


def test_toy_language_without_path_hook_keeps_skip_parts(tmp_path):
    language = ToyLanguage()
    (tmp_path / "production.toy").touch()
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor" / "hidden.toy").touch()
    assert list(source_files(tmp_path, language)) == [tmp_path / "production.toy"]

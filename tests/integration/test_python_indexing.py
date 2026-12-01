"""Build Python and mixed indexes through the public language registry."""

import pytest

from codesense.indexing import build_index
from codesense.lang import LANGUAGES

pytestmark = pytest.mark.slow


def test_file_results_keep_file_level_parse_quality(tmp_path):
    from codesense.index import Index, IndexMeta
    from codesense.search import search

    (tmp_path / "main.py").write_text("def ready(): return 1\ndef unfinished(\n")
    (tmp_path / "other.py").write_text("def other(): pass\n")
    built = build_index(tmp_path, segment=False)
    ctx = Index(
        IndexMeta("python", str(tmp_path), "now", language="python"), built.payload
    ).to_context()
    result = search("ready", ctx, route="lexical", target="file", trace=False)
    assert result.hits[0].kind == "file"
    assert result.hits[0].parse_status == "recovered"


def test_registered_python_graph_preserves_imports_and_broad_references(tmp_path):
    (tmp_path / "lib.py").write_text("def run(): pass\n")
    (tmp_path / "entry.py").write_text("import lib\ndef caller(): lib.run()\n")
    result = build_index(tmp_path, segment=False)
    assert "python" in LANGUAGES.names()
    assert result.stats.languages == ("python",)
    assert result.stats.relation_failures == 0
    kinds = {row["kind"] for row in result.payload["edges"]}
    assert {"calls", "imports", "references", "in_file"} <= kinds
    assert result.stats.calls == 0
    assert result.stats.relation_counts["calls"] == 1


def test_mixed_default_build_and_error_only_module_are_preserved(tmp_path):
    (tmp_path / "A.java").write_text("class A { void run() {} }")
    (tmp_path / "ready.py").write_text("def ready(): return 1\ndef unfinished(\n")
    (tmp_path / "broken.py").write_text("def (\n")
    (tmp_path / "__init__.py").write_text("")
    result = build_index(tmp_path, segment=False)
    assert result.stats.languages == ("java", "python")
    assert result.stats.failed == 0
    files = {row["file"] for row in result.payload["symbols"] if row["kind"] == "file"}
    assert files == {"A.java", "ready.py", "broken.py", "__init__.py"}
    assert {"ready.py", "broken.py"} <= result.payload["scan_diagnostics"].keys()
    assert any(row["name"] == "ready" for row in result.payload["symbols"])

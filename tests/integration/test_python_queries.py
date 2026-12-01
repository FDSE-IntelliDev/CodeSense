"""Offline Python retrieval through the same public search contracts as Java."""

import pytest

from codesense.index import Index, IndexMeta
from codesense.indexing import build_index
from codesense.search import search

pytestmark = pytest.mark.slow


def test_python_function_method_variable_and_decorator_targets(tmp_path):
    (tmp_path / "main.py").write_text(
        "timeout = 30\ndef run(): pass\nclass Service:\n timeout = 5\n"
        " @marker\n def run(self): pass\n"
    )
    (tmp_path / "other.py").write_text("def unrelated(): pass\n")
    built = build_index(tmp_path, segment=False)
    ctx = Index(
        IndexMeta("python", str(tmp_path), "now", language="python"), built.payload
    ).to_context()
    callables = search("run", ctx, route="lexical", target="function", trace=False)
    assert {hit.qualified_name for hit in callables} == {"run", "Service.run"}
    methods = search("run", ctx, route="lexical", target="method", trace=False)
    assert [hit.qualified_name for hit in methods] == ["Service.run"]
    variables = search("timeout", ctx, route="lexical", target="variable", trace=False)
    assert {hit.kind for hit in variables} == {"field", "variable"}
    decorated = search("@marker", ctx, route="lexical", target="function", trace=False)
    assert [hit.qualified_name for hit in decorated] == ["Service.run"]

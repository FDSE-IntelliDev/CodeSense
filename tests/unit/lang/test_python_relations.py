"""Python relation semantics over actual scanner facts, without target execution."""

import pytest

from codesense.indexing.relations import build_relation_edges
from codesense.lang import IndexedDeclaration, IndexedSource, RelationContext
from codesense.lang.python import PythonLanguage

pytestmark = pytest.mark.slow


def context_for(sources):
    language = PythonLanguage()
    scanned = [(path, language.scan_file(text, path=path)) for path, text in sources.items()]
    declarations = []
    records = []
    next_id = 1
    for path, scan in scanned:
        indexed = tuple(
            IndexedDeclaration(next_id + i, path, decl) for i, decl in enumerate(scan.declarations)
        )
        next_id += len(indexed)
        declarations.extend(indexed)
        records.append((path, scan, indexed))
    files = tuple(
        IndexedSource(path, next_id + i, scan, indexed)
        for i, (path, scan, indexed) in enumerate(records)
    )
    return RelationContext(tuple(declarations), files)


def edges_for(sources):
    from codesense.lang.python.relations import derive_python_graph

    ctx = context_for(sources)
    labels = {d.symbol_id: f"{d.file}:{d.declaration.qualified_name}" for d in ctx.declarations}
    labels.update({f.symbol_id: f.file for f in ctx.files})
    batch = derive_python_graph(ctx)
    rows = build_relation_edges(batch.facts, symbol_ids=labels)
    return {(labels[e["source_id"]], labels[e["target_id"]], e["kind"]): e for e in rows}, batch


def test_contains_and_calls_preserve_exact_lexical_owner():
    edges, _ = edges_for(
        {
            "main.py": (
                "def helper(): pass\nclass S:\n    def helper(self): pass\n"
                "    def run(self):\n        helper()\n        self.helper()\n"
                "        def nested():\n            helper()\n"
            )
        }
    )
    assert ("main.py:S", "main.py:S.run", "contains") in edges
    assert ("main.py:S.run", "main.py:S.run.nested", "contains") in edges
    assert ("main.py:S.run", "main.py:helper", "calls") in edges
    assert ("main.py:S.run", "main.py:S.helper", "calls") in edges
    assert ("main.py:S.run.nested", "main.py:helper", "calls") in edges


def test_calls_and_imports_materialize_same_origin_references():
    edges, _ = edges_for(
        {
            "pkg/__init__.py": "",
            "pkg/mod.py": "def run(): pass\n",
            "entry.py": (
                "import pkg.mod as m\nfrom pkg.mod import run\ndef caller():\n m.run()\n run()\n"
            ),
        }
    )
    assert ("entry.py", "pkg/mod.py", "imports") in edges
    assert ("entry.py", "pkg/mod.py:run", "imports") in edges
    assert ("entry.py:caller", "pkg/mod.py:run", "calls") in edges
    for (source, target, kind), edge in edges.items():
        if kind in {"imports", "calls"}:
            reference = edges[source, target, "references"]
            assert reference["confidence"] == edge["confidence"]
            assert reference["provenance"] == edge["provenance"]
            assert reference["site"] == edge["site"]


def test_direct_inheritance_and_override_keep_typed_confidence():
    edges, _ = edges_for(
        {
            "main.py": (
                "class Base:\n def run(self): pass\n"
                "class Child(Base):\n def run(self): pass\n"
                "class Multi(Base, Child):\n def run(self): pass\n"
            )
        }
    )
    assert edges["main.py:Child", "main.py:Base", "extends"]["confidence"] == 1.0
    assert edges["main.py:Child.run", "main.py:Base.run", "overrides"]["confidence"] == 0.9
    assert not any(
        source == "main.py:Multi.run" and kind == "overrides" for source, _, kind in edges
    )


def test_unresolved_dynamic_and_broken_calls_never_gain_edges():
    edges, batch = edges_for(
        {
            "main.py": (
                "def target(): pass\ndef caller(obj):\n obj.target()\n"
                " good() + @ target()\n target()\ndef safe(): target()\n"
            )
        }
    )
    calls = [(source, target) for source, target, kind in edges if kind == "calls"]
    # The damaged scope could hide a local shadow; a clean sibling still resolves.
    assert calls == [("main.py:safe", "main.py:target")]
    assert batch.diagnostics.unresolved > 0


def test_repeated_targets_do_not_emit_even_with_known_candidate_ids():
    edges, batch = edges_for(
        {"main.py": ("def target(): pass\ndef target(): pass\ndef caller(): target()\n")}
    )
    assert not any(kind == "calls" for _, _, kind in edges)
    assert batch.diagnostics.ambiguous > 0

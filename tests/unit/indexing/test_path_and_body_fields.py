"""Tests for IndexField.PATH and bounded IndexField.BODY extraction."""

from __future__ import annotations

from pathlib import Path

from codesense.indexing.pipeline import build_index
from codesense.indexing.postings import (
    BODY_TERM_LIMIT,
    body_terms,
    path_terms,
)
from codesense.lang.base import Declaration
from codesense.lang.java.scanner import JavaDeclarationScanner
from codesense.lang.python.scanner import PythonDeclarationScanner
from codesense.ql.fields import DEFAULT_FIELD_WEIGHTS, FieldWeights, IndexField
from codesense.text.split import split_identifier


def test_field_weights_include_low_weight_path_and_body_and_allow_ablation():
    assert DEFAULT_FIELD_WEIGHTS.weight(IndexField.PATH) == 0.25
    assert DEFAULT_FIELD_WEIGHTS.weight(IndexField.BODY) == 0.18
    assert DEFAULT_FIELD_WEIGHTS.body < DEFAULT_FIELD_WEIGHTS.path < DEFAULT_FIELD_WEIGHTS.doc
    disabled = FieldWeights(path=0.0, body=0.0)
    assert disabled.weight(IndexField.PATH) == 0.0
    assert disabled.weight(IndexField.BODY) == 0.0


def test_path_terms_strip_extension_and_placeholder_stems():
    terms = [term for term, field in path_terms("qutebrowser/misc/elf.py", split_identifier)]
    assert terms == ["qutebrowser", "misc", "elf"]
    assert all(field == "path" for _, field in path_terms("a/b/file_utils.py", split_identifier))
    init_terms = [
        term for term, _ in path_terms("qutebrowser/mainwindow/__init__.py", split_identifier)
    ]
    assert "init" not in init_terms and "mainwindow" in init_terms


def test_body_terms_deterministic_literal_filter_and_budget():
    declaration = Declaration(
        name="_find_versions",
        kind="function",
        body_identifiers=("ParseError", "UnicodeDecodeError", "partial_chromium_bytes"),
        body_literals=(
            r"\x00QtWebEngine/([0-9.]+) Chrome/([0-9.]+)\x00",
            "No match in .rodata",
            "statusbar.widgets",
            "https://github.com/python/typeshed/issues/1467",
            "0f01c69f1e2528b935359cfe578530722bca2c59",
            "Please check your network configuration and retry the operation later now",
        ),
    )
    extracted = dict(body_terms(declaration, split_identifier))
    assert all(field == "body" for field in extracted.values())
    for expected in (
        "parseerror",
        "parse",
        "chromium",
        "qtwebengine",
        "qt",
        "chrome",
        "rodata",
        "statusbar",
        "widgets",
    ):
        assert expected in extracted
    assert "github" not in extracted
    assert "typeshed" not in extracted
    assert "0f01c69f1e2528b935359cfe578530722bca2c59" not in extracted
    assert "network" not in extracted

    # Budget is strictly bounded at BODY_TERM_LIMIT even on large bodies.
    tags = [f"{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(80)]
    huge = Declaration(
        name="huge",
        kind="function",
        body_identifiers=tuple(f"ident{tag}token" for tag in tags),
        body_literals=tuple(f"config.section{tag}.key" for tag in tags[:40]),
    )
    assert len(body_terms(huge, split_identifier)) == BODY_TERM_LIMIT


def test_python_scanner_extracts_body_facts_without_crossing_nested_scopes():
    source = '''
def _find_versions(data: bytes):
    """Find the version numbers in the given data."""
    pattern = br'\\x00QtWebEngine/([0-9.]+) Chrome/([0-9.]+)\\x00'
    if not pattern:
        raise ParseError("No match in .rodata")

    def inner_helper():
        secret_nested_token = "nested.only.key"
        return secret_nested_token

    return inner_helper()
'''
    result = PythonDeclarationScanner.for_python().scan(source)
    by_name = {decl.name: decl for decl in result.declarations}
    outer = by_name["_find_versions"]
    inner = by_name["inner_helper"]
    assert "ParseError" in outer.body_identifiers
    assert "secret_nested_token" not in outer.body_identifiers
    assert "secret_nested_token" in inner.body_identifiers
    assert any("QtWebEngine" in lit for lit in outer.body_literals)
    assert any(".rodata" in lit for lit in outer.body_literals)
    # Docstring must not duplicate into body_literals.
    assert not any("version numbers" in lit for lit in outer.body_literals)
    assert not any("nested.only.key" in lit for lit in outer.body_literals)
    assert any("nested.only.key" in lit for lit in inner.body_literals)


def test_java_scanner_extracts_direct_method_body_facts_only():
    source = """
package demo.elf;

public class ElfInspector {
    public String parseHeader() {
        String marker = "QtWebEngine/Chrome .rodata";
        Runnable nested = new Runnable() {
            public void run() {
                String innerOnly = "inner.secret.key";
            }
        };
        return marker;
    }
}
"""
    result = JavaDeclarationScanner.for_java().scan(source)
    by_name = {decl.name: decl for decl in result.declarations}
    method = by_name["parseHeader"]
    cls = by_name["ElfInspector"]
    assert "marker" in method.body_identifiers
    assert "innerOnly" not in method.body_identifiers
    assert any("QtWebEngine" in lit for lit in method.body_literals)
    assert not any("inner.secret.key" in lit for lit in method.body_literals)
    assert cls.body_identifiers == () and cls.body_literals == ()


def test_build_index_indexes_path_and_body_postings_for_files_and_declarations(tmp_path: Path):
    target = tmp_path / "qutebrowser/misc/elf.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        '''def _find_versions(data: bytes):
    """Find versions."""
    pattern = br"\\x00QtWebEngine/([0-9.]+) Chrome/([0-9.]+)\\x00"
    raise ParseError("No match in .rodata")
''',
        encoding="utf-8",
    )
    built = build_index(tmp_path)
    postings = built.payload["postings"]
    symbols = {row["symbol_id"]: row for row in built.payload["symbols"]}
    func_id = next(sid for sid, row in symbols.items() if row["name"] == "_find_versions")
    file_id = next(sid for sid, row in symbols.items() if row["kind"] == "file")

    elf_entries = {(entry["symbol_id"], entry["field"]) for entry in postings.get("elf", [])}
    assert (func_id, "path") in elf_entries
    assert (file_id, "path") in elf_entries

    for term in ("qtwebengine", "chrome", "rodata", "parseerror"):
        entries = {(entry["symbol_id"], entry["field"]) for entry in postings.get(term, [])}
        assert (func_id, "body") in entries

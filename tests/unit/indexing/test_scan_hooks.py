"""Exercise optional scanner and graph hooks without a parser dependency."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from codesense.indexing import build_index
from codesense.lang import (
    Declaration,
    Invocation,
    ParserUnavailableError,
    RelationBatch,
    RelationContext,
    RelationDiagnostics,
    RelationFact,
    ScanDiagnostic,
    ScanDiagnostics,
    ScanResult,
    SourceSpan,
)


class LegacyAdapter:
    name = "legacy"
    file_globs = ("*.legacy",)
    skip_parts = ()
    indexed_kinds = frozenset({"function"})
    container_kinds = frozenset()

    def scan(self, source: str) -> ScanResult:
        return ScanResult(
            (
                Declaration("caller", "function", calls=(Invocation("callee", line=1),)),
                Declaration("callee", "function"),
            )
        )

    def expansions(self) -> dict:
        return {}

    def derive_relations(self, context: RelationContext) -> RelationBatch:
        return RelationBatch()


class HookAdapter(LegacyAdapter):
    name = "hook"
    file_globs = ("*.hook",)

    def __init__(self) -> None:
        self.scans: dict[str, ScanResult] = {}
        self.context: RelationContext | None = None

    def scan(self, source: str) -> ScanResult:
        raise AssertionError("scan_file must handle every file")

    def scan_file(self, source: str, *, path: str) -> ScanResult:
        assert path not in self.scans
        if source == "unavailable":
            raise ParserUnavailableError(self.name, "missing grammar")
        if source == "error":
            result = ScanResult(
                (),
                diagnostics=ScanDiagnostics(
                    (ScanDiagnostic("error", SourceSpan(1, 0, 1, 5), "invalid syntax"),),
                    skipped_declarations=1,
                ),
            )
        else:
            result = super().scan(source) if source else ScanResult(())
        self.scans[path] = result
        return result

    def derive_relations(self, context: RelationContext) -> RelationBatch:
        raise AssertionError("derive_graph owns relation resolution")

    def derive_graph(self, context: RelationContext) -> RelationBatch:
        assert self.context is None
        self.context = context
        if not context.declarations:
            return RelationBatch()
        caller, callee = (declaration.symbol_id for declaration in context.declarations)
        first_file = context.files[0].symbol_id
        return RelationBatch(
            (
                RelationFact(callee, caller, "calls", confidence=0.7),
                RelationFact(callee, caller, "calls", confidence=0.9),
                RelationFact(caller, first_file, "imports"),
                RelationFact(caller, callee, "references"),
            ),
            RelationDiagnostics(unresolved=2, ambiguous=1),
        )


def test_legacy_adapter_requires_no_new_methods(tmp_path: Path) -> None:
    (tmp_path / "main.legacy").write_text("source")
    result = build_index(tmp_path, languages=[LegacyAdapter()])
    assert result.stats.calls == 1
    assert result.stats.symbols == 3


def test_scan_file_gets_relative_posix_path_once(tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "__init__.hook").write_text("")
    (package / "main.hook").write_text("source")
    adapter = HookAdapter()

    build_index(tmp_path, languages=[adapter])

    assert set(adapter.scans) == {"pkg/__init__.hook", "pkg/main.hook"}
    assert adapter.context is not None
    init, main = adapter.context.files
    assert init.scan is adapter.scans[init.file]
    assert main.scan is adapter.scans[main.file]
    assert init.declarations == ()
    assert main.declarations == adapter.context.declarations
    assert max(node.symbol_id for node in main.declarations) < init.symbol_id < main.symbol_id


def test_adapter_graph_hook_excludes_generic_call_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_builder(*args: object) -> None:
        pytest.fail("GraphBuilder constructed for an adapter-owned graph")

    monkeypatch.setattr("codesense.indexing.pipeline.GraphBuilder", unexpected_builder)
    (tmp_path / "main.hook").write_text("source")
    result = build_index(tmp_path, languages=[HookAdapter()])

    assert result.stats.relation_failures == 0
    assert result.stats.calls == 0
    calls = [edge for edge in result.payload["edges"] if edge["kind"] == "calls"]
    assert [(edge["source_id"], edge["target_id"]) for edge in calls] == [(2, 1)]
    assert sum(edge["kind"] == "in_file" for edge in result.payload["edges"]) == 2


def test_error_only_file_still_has_file_node_and_diagnostics(tmp_path: Path) -> None:
    (tmp_path / "broken.hook").write_text("error")
    (tmp_path / "empty.hook").write_text("")
    result = build_index(tmp_path, languages=[HookAdapter()])

    assert [(row["name"], row["kind"]) for row in result.payload["symbols"]] == [
        ("broken.hook", "file"),
        ("empty.hook", "file"),
    ]
    assert (result.stats.recovered_files, result.stats.complete_files, result.stats.failed) == (
        1,
        1,
        0,
    )
    expected = {
        "broken.hook": {
            "items": [{"code": "error", "span": [1, 0, 1, 5], "message": "invalid syntax"}],
            "recovered_declarations": 0,
            "skipped_declarations": 1,
        }
    }
    assert json.loads(json.dumps(result.payload["scan_diagnostics"])) == expected


def test_stats_languages_describe_scanned_files_not_registered_adapters(tmp_path: Path) -> None:
    (tmp_path / "main.legacy").write_text("source")
    result = build_index(tmp_path, languages=[HookAdapter(), LegacyAdapter()])
    assert result.stats.languages == ("legacy",)


def test_unavailable_parser_fails_build_instead_of_publishing_empty_index(tmp_path: Path) -> None:
    (tmp_path / "main.hook").write_text("unavailable")
    with pytest.raises(ParserUnavailableError, match="missing grammar"):
        build_index(tmp_path, languages=[HookAdapter()])


def test_adapter_edge_counts_use_deduplicated_relation_counts(tmp_path: Path) -> None:
    (tmp_path / "main.legacy").write_text("source")
    (tmp_path / "main.hook").write_text("source")
    result = build_index(tmp_path, languages=[LegacyAdapter(), HookAdapter()])

    assert result.stats.languages == ("hook", "legacy")
    assert result.stats.calls == 1
    assert result.stats.imports == 0
    # The legacy call retains its Java-compatible broad reference counterpart.
    assert result.stats.references == 1
    assert result.stats.relation_counts == {"calls": 1, "imports": 1, "references": 1}
    assert result.stats.relation_unresolved == 2
    assert result.stats.relation_ambiguous == 1
    assert result.stats.edges == len(result.payload["edges"]) == 9

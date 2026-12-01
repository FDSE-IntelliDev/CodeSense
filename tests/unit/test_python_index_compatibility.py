"""Identity and partial-parse quality survive the actual saved result path."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from codesense.index import Index, IndexMeta
from codesense.ql.frag import Frag
from codesense.ql.operators import only
from codesense.ql.script import ScriptError, run_script
from codesense.ql.term_resolution import TermResolver
from codesense.search import search
from scripts.evaluation import _hit_dict


def index_fixture():
    return Index(
        IndexMeta("mixed", ".", "today", language="java, python"),
        {
            "symbols": [
                {
                    "symbol_id": 1,
                    "name": "ready",
                    "kind": "method",
                    "file": "main.py",
                    "span": [1, 3],
                    "container": "S",
                    "qualified_name": "S.ready",
                    "language": "python",
                    "parse_status": "recovered",
                    "definition_line": 2,
                },
                {
                    "symbol_id": 2,
                    "name": "other",
                    "kind": "method",
                    "file": "A.java",
                    "span": [1, 1],
                    "language": "java",
                },
            ],
            "postings": {
                "ready": [{"symbol_id": 1, "field": "name", "tf": 1}],
                "@GetMapping": [{"symbol_id": i, "field": "annotation", "tf": 1} for i in (1, 2)],
            },
            "edges": [],
            "declaration_count": 2,
            "scan_diagnostics": {
                "main.py": {
                    "items": [
                        {"code": "error", "span": [3, 0, 3, 5], "message": "partial"},
                    ],
                    "recovered_declarations": 1,
                    "skipped_declarations": 0,
                }
            },
        },
    )


def test_identity_quality_and_diagnostics_round_trip(tmp_path):
    original = index_fixture()
    original.meta = replace(original.meta, parser_versions=(("python", "adapter-test"),))
    original.save(tmp_path)
    loaded = Index.load(tmp_path)
    assert loaded.meta.parser_versions == (("python", "adapter-test"),)
    ctx = loaded.to_context()
    element = ctx.symbols.get(1)
    assert (element.qualified_name, element.parse_status, element.definition_line) == (
        "S.ready",
        "recovered",
        2,
    )
    assert ctx.languages == ("java", "python")
    assert ctx.parse_diagnostics[0].span == (3, 0, 3, 5)
    assert loaded.meta.format_version == 3


def test_mixed_framework_scope_survives_reload(tmp_path):
    index_fixture().save(tmp_path)
    assert TermResolver(Index.load(tmp_path).to_context()).symbol_ids("@RequestMapping") == {2}


def test_legacy_v3_defaults_remain_readable(tmp_path):
    index = index_fixture()
    index.payload["symbols"][1].pop("language")
    index.payload["scan_diagnostics"] = {}
    index.save(tmp_path)
    meta = json.loads((tmp_path / "meta.json").read_text())
    meta.pop("parser_versions", None)
    (tmp_path / "meta.json").write_text(json.dumps(meta))
    element = Index.load(tmp_path).to_context().symbols.get(2)
    assert (element.qualified_name, element.parse_status, element.definition_line) == (
        "",
        "complete",
        0,
    )
    assert TermResolver(Index.load(tmp_path).to_context()).symbol_ids("@RequestMapping") == {2}


def test_search_and_hit_dict_preserve_identity_and_append_parse_notes():
    ctx = index_fixture().to_context()
    clean = search("ready", replace(ctx, parse_diagnostics=()), route="lexical", trace=False)
    partial = search("ready", ctx, route="lexical", trace=False)
    assert partial.notes[:-1] == clean.notes
    hit = partial.hits[0]
    saved = json.loads(json.dumps(_hit_dict(hit)))
    assert tuple(saved[k] for k in ("container", "qualified_name", "language", "parse_status")) == (
        "S",
        "S.ready",
        "python",
        "recovered",
    )
    assert "recovered" in hit.why
    empty = search("nothingmatches", ctx, route="lexical", trace=False)
    assert empty.notes and not empty.hits
    legacy = _hit_dict(SimpleNamespace(name="legacy"))
    assert legacy["qualified_name"] == "" and legacy["parse_status"] == "complete"


def test_script_where_can_read_quality_but_not_internal_attributes():
    ctx = index_fixture().to_context()
    base = Frag(nodes=ctx.symbols.get_many((1, 2)))
    answer = run_script(
        'answer = only(base, where=lambda e: e.qualified_name == "S.ready" and '
        'e.parse_status == "recovered" and e.definition_line == 2 and e.language == "python")',
        {"only": only, "base": base},
    )
    assert set(answer.nodes) == {1}
    with pytest.raises(ScriptError):
        run_script("answer = base.__class__", {"base": base})

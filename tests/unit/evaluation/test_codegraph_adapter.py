"""Protocol conversion must never change ranking or measured command time."""

import json

import pytest

from tests.codegraph_support import make_source


def _row(**changes: object) -> dict:
    node = {"id": "n1", "name": "run", "kind": "method", "filePath": "src/A.java", "startLine": 1}
    node.update(changes)
    return {"node": node, "score": 3.5}


def test_json_conversion_preserves_order_and_command_elapsed(tmp_path, monkeypatch) -> None:
    from evaluation.codegraph import adapter as module
    from evaluation.codegraph.models import CommandResult

    root = make_source(tmp_path)
    client = module.CodeGraphAdapter("codegraph", query_timeout=1, index_timeout=2)
    command = CommandResult(
        ("query",), 0, json.dumps([_row(), _row(id="n2")]).encode(), b"truncated", 2.0
    )
    monkeypatch.setattr(client, "_execute", lambda *a, **k: command)
    result = client.search(root, " query ", 2)
    assert result.search_elapsed == 2.0
    assert [hit.symbol_id for hit in result.hits] == ["n1", "n2"]
    assert [hit.rank for hit in result.hits] == [1, 2]
    assert result.hits[0].kind == "method"
    assert result.hits[0].file == "src/A.java"
    assert result.command.stderr == b"truncated"


@pytest.mark.parametrize(
    "row",
    [
        _row(id=""),
        _row(startLine=True),
        _row(startLine=0),
        _row(filePath="../outside.java"),
        {**_row(), "score": True},
        {**_row(), "score": float("nan")},
        {**_row(), "score": float("inf")},
        {"node": {}},
    ],
)
def test_malformed_hit_rejects_whole_query(tmp_path, monkeypatch, row) -> None:
    from evaluation.codegraph.adapter import CodeGraphAdapter
    from evaluation.codegraph.models import CodeGraphError, CommandResult

    root = make_source(tmp_path)
    client = CodeGraphAdapter("codegraph", query_timeout=1, index_timeout=2)
    raw = CommandResult((), 0, json.dumps([_row(), row]).encode(), b"", 0.1)
    monkeypatch.setattr(client, "_execute", lambda *a, **k: raw)
    with pytest.raises(CodeGraphError) as error:
        client.search(root, "query", 2)
    assert error.value.kind == "protocol_error"
    assert error.value.command is raw


def test_missing_and_symlink_files_are_not_valid_hits(tmp_path, monkeypatch) -> None:
    from evaluation.codegraph.adapter import CodeGraphAdapter
    from evaluation.codegraph.models import CodeGraphError, CommandResult

    root = make_source(tmp_path / "root")
    outside = tmp_path / "outside.java"
    outside.write_text("class Outside {}")
    (root / "escape.java").symlink_to(outside)
    client = CodeGraphAdapter("codegraph", query_timeout=1, index_timeout=2)
    for path in ("missing.java", "escape.java"):
        raw = CommandResult((), 0, json.dumps([_row(filePath=path)]).encode(), b"", 0.1)
        monkeypatch.setattr(client, "_execute", lambda *a, raw=raw, **k: raw)
        with pytest.raises(CodeGraphError):
            client.search(root, "query", 2)


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True])
def test_invalid_timeouts_fail_before_launch(timeout) -> None:
    from evaluation.codegraph.adapter import CodeGraphAdapter

    with pytest.raises(ValueError):
        CodeGraphAdapter("codegraph", query_timeout=timeout, index_timeout=2)


def test_command_clock_stops_before_conversion(tmp_path, monkeypatch) -> None:
    from evaluation.codegraph import adapter as module

    root = make_source(tmp_path)
    clock = [0.0]
    payload = json.dumps([_row()]).encode()

    class Process:
        returncode = 0

        def __init__(self, *args, **kwargs):
            pass

        def communicate(self, timeout=None):
            clock[0] += 2.0
            return payload, b""

    original = module._parse_hit

    def slow_conversion(*args):
        clock[0] += 100.0
        return original(*args)

    monkeypatch.setattr(module.subprocess, "Popen", Process)
    monkeypatch.setattr(module.time, "perf_counter", lambda: clock[0])
    monkeypatch.setattr(module, "_parse_hit", slow_conversion)
    result = module.CodeGraphAdapter("cg", query_timeout=1, index_timeout=2).search(root, "q", 1)
    assert clock[0] == 102.0
    assert result.search_elapsed == 2.0

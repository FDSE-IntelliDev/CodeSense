"""Exercise the real subprocess boundary without downloading CodeGraph."""

import json
import subprocess

import pytest

from tests.codegraph_support import make_cli, make_source


def test_native_argv_stderr_empty_and_failures(tmp_path, monkeypatch) -> None:
    from evaluation.codegraph.adapter import CodeGraphAdapter
    from evaluation.codegraph.models import CodeGraphError

    cli = make_cli(tmp_path)
    root = make_source(tmp_path / "root")
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("CG_CALLS", str(calls))
    client = CodeGraphAdapter(str(cli), query_timeout=2, index_timeout=2)
    query = '-a "quoted text" 中文 $(touch /tmp/never-run-codegraph)'
    result = client.search(root, query, 1)
    assert result.hits[0].name == "run"
    assert result.command.stderr
    assert json.loads(calls.read_text().splitlines()[0]) == [
        "query",
        "--path",
        str(root),
        "--limit",
        "1",
        "--json",
        "--",
        query,
    ]
    assert client.search(root, "empty", 1).hits == ()
    for query, kind in [("error", "command_error"), ("badjson", "protocol_error")]:
        with pytest.raises(CodeGraphError) as error:
            client.search(root, query, 1)
        assert error.value.kind == kind
        assert error.value.command.elapsed >= 0
    assert client.read_version() == "1.2.3"


def test_timeout_kills_child_and_keeps_partial_output(tmp_path, monkeypatch) -> None:
    from evaluation.codegraph.adapter import CodeGraphAdapter
    from evaluation.codegraph.models import CodeGraphError

    pid_file = tmp_path / "child.pid"
    monkeypatch.setenv("CG_CHILD_PID", str(pid_file))
    client = CodeGraphAdapter(str(make_cli(tmp_path)), query_timeout=0.3, index_timeout=2)
    with pytest.raises(CodeGraphError) as error:
        client.search(make_source(tmp_path / "root"), "wait", 1)
    assert error.value.kind == "timeout"
    assert b"partial" in error.value.command.stdout
    pid = int(pid_file.read_text())
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    assert not state.stdout.strip() or state.stdout.strip().startswith("Z")


def test_cancelled_communicate_reaps_process(tmp_path, monkeypatch) -> None:
    from evaluation.codegraph import adapter as module
    from evaluation.codegraph.models import CodeGraphError

    original = module.subprocess.Popen
    processes = []

    class InterruptedProcess(original):
        def communicate(self, *args, **kwargs):
            if not getattr(self, "interrupted", False):
                self.interrupted = True
                processes.append(self)
                raise KeyboardInterrupt
            return super().communicate(*args, **kwargs)

    client = module.CodeGraphAdapter(str(make_cli(tmp_path)), query_timeout=2, index_timeout=2)
    monkeypatch.setattr(module.subprocess, "Popen", InterruptedProcess)
    with pytest.raises(CodeGraphError) as error:
        client.search(make_source(tmp_path / "root"), "wait", 1)
    assert error.value.kind == "cancelled"
    assert processes[0].poll() is not None

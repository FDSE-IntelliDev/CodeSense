import json

from tests.codegraph_support import make_cli
from tests.unit.evaluation.test_hit_identity import checkout, git


def test_native_aligned_native(tmp_path, monkeypatch):
    from evaluation.codegraph.adapter import CodeGraphAdapter
    from evaluation.codegraph.index import CodeGraphIndexManager
    from evaluation.codegraph.runner import CodeGraphRunner

    data = tmp_path / "codegraph"
    projects = tmp_path / "projects"
    projects.mkdir()
    src = projects / "src"
    checkout(src)
    (src / "tests").mkdir()
    (src / "tests/x.py").write_text("pass")
    (src / "foo_test.py").write_text("pass")
    (src / ".gitignore").write_text("omit.py\n")
    (src / "omit.py").write_text("pass")
    git(src, "add", "-f", ".")
    git(src, "-c", "user.name=t", "-c", "user.email=a@b.c", "commit", "-qm", "files")
    commit = git(src, "rev-parse", "HEAD")
    root = src.rename(projects / f"example__demo__{commit}")
    adapter = CodeGraphAdapter(str(make_cli(tmp_path)), query_timeout=4, index_timeout=4)

    def manager(scope):
        return CodeGraphIndexManager(
            adapter,
            data_root=data,
            projects_dir=projects,
            expected_version="1.2.3",
            source_scope=scope,
        )

    def prep(scope):
        return manager(scope).prepare("example/demo", commit)

    prep("native")
    meta = data / ".metadata" / (root.name + ".json")
    blob = json.loads(meta.read_bytes())
    blob.pop("source_scope", None)
    meta.write_text(json.dumps(blob))
    before = meta.read_bytes()
    aligned = prep("aligned")
    assert aligned.root != root and (aligned.root / "a.py").exists()
    for name in ("tests/x.py", "foo_test.py", "omit.py"):
        assert not (aligned.root / name).exists() and (root / name).exists()
    info = json.loads((meta.parent / "aligned" / meta.name).read_bytes())
    assert info["excluded_test_file_count"] == 2 and info["included_file_count"] == 2
    assert prep("native").reused and prep("aligned").reused and meta.read_bytes() == before
    assert not git(root, "status", "--porcelain", "--untracked-files=no")
    runner = CodeGraphRunner(
        adapter,
        manager("aligned"),
        limit=1,
        query_limit=0,
        include_test_files=False,
        rebuild_index=False,
        exclude_kinds=("import",),
    )
    bench = tmp_path / "bench.jsonl"
    bench.write_text(
        json.dumps(
            dict(
                query_id="1",
                repo="example/demo",
                base_commit=commit,
                query="run",
                answer=[dict(file="a.py", functions=["Outer.Inner.f"])],
            )
        )
    )
    monkeypatch.setenv(
        "CG_JSON",
        json.dumps(
            [
                dict(node=dict(id=k, name="f", kind=k, filePath="a.py", startLine=5), score=1)
                for k in ("import", "method")
            ]
        ),
    )
    calls = tmp_path / "calls"
    monkeypatch.setenv("CG_CALLS", str(calls))
    doc = json.loads(runner.run(bench, data / "outputs").read_bytes())
    assert "60" in calls.read_text()
    route = doc["cases"][0]["evaluation"]["routes"]["codegraph-aligned"]
    assert route["metrics"]["function_recall"] == 1
    assert route["filtered_out_count"] == 1 and route["hits"][0]["rank"] == 1

"""Share pinned source checkouts while keeping each tool's indexes independent."""

import json

import pytest

from tests.codegraph_support import make_cli, make_git_checkout


def _manager(tmp_path):
    from evaluation.codegraph.adapter import CodeGraphAdapter
    from evaluation.codegraph.index import CodeGraphIndexManager

    data = tmp_path / "codegraph"
    commit, root = make_git_checkout(tmp_path)
    adapter = CodeGraphAdapter(str(make_cli(tmp_path)), query_timeout=2, index_timeout=2)
    manager = CodeGraphIndexManager(
        adapter, data_root=data, projects_dir=tmp_path / "projects", expected_version="1.2.3"
    )
    return manager, commit, root


def test_prepare_shared_checkout_once_and_reuse_across_managers(tmp_path, monkeypatch) -> None:
    manager, commit, root = _manager(tmp_path)
    calls = tmp_path / "calls"
    monkeypatch.setenv("CG_CALLS", str(calls))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    codesense_index = manager.projects_dir / ".indexes" / root.name
    codesense_index.mkdir(parents=True)
    sentinel = codesense_index / "index.json"
    sentinel.write_text("preserve")
    first = manager.prepare("example/demo", commit)
    manager.prepare("example/demo", commit)
    assert first.root == root
    assert (root / ".codegraph/codegraph.db").is_file()
    assert (manager.data_root / ".metadata" / f"{root.name}.json").is_file()
    assert not (manager.projects_dir / ".metadata").exists()
    assert sentinel.read_text() == "preserve"
    from evaluation.codegraph.index import CodeGraphIndexManager

    second = CodeGraphIndexManager(
        manager.adapter,
        data_root=manager.data_root,
        projects_dir=manager.projects_dir,
        expected_version="1.2.3",
    ).prepare("example/demo", commit)
    assert second.reused
    records = [json.loads(line) for line in calls.read_text().splitlines()]
    assert sum(args[0] == "init" for args in records) == 1


def test_missing_shared_checkout_clones_exact_commit(tmp_path, monkeypatch) -> None:
    manager, commit, root = _manager(tmp_path)
    origin = tmp_path / "origin"
    root.rename(origin)
    # Rewrite only this test's GitHub URL to a real local Git repository.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/example/demo.git")
    info = manager.prepare("example/demo", commit)
    assert info.root == root
    assert (root / "src/A.java").read_text() == "class A { void run() {} }\n"
    assert info.index_dir == root / ".codegraph"
    assert not (manager.data_root / "projects").exists()


def test_shared_checkout_wrong_head_rejected_without_switching(tmp_path) -> None:
    import subprocess

    from evaluation.codegraph.models import CodeGraphError

    manager, commit, root = _manager(tmp_path)
    wrong_commit = "0" * len(commit)
    moved = root.with_name(f"example__demo__{wrong_commit}")
    root.rename(moved)
    with pytest.raises(CodeGraphError, match="HEAD does not match"):
        manager.prepare("example/demo", wrong_commit)
    assert (
        subprocess.check_output(["git", "-C", str(moved), "rev-parse", "HEAD"], text=True).strip()
        == commit
    )
    assert not (moved / ".codegraph").exists()


def test_dirty_source_rejected_before_initializing(tmp_path) -> None:
    from evaluation.codegraph.models import CodeGraphError

    manager, commit, root = _manager(tmp_path)
    (root / "src/A.java").write_text("changed")
    with pytest.raises(CodeGraphError) as error:
        manager.prepare("example/demo", commit)
    assert error.value.kind == "checkout_error"
    assert not (root / ".codegraph").exists()


def test_missing_metadata_and_wrong_version_require_explicit_rebuild(tmp_path) -> None:
    from evaluation.codegraph.index import CodeGraphIndexManager
    from evaluation.codegraph.models import CodeGraphError

    manager, commit, root = _manager(tmp_path)
    manager.adapter.initialize(root)
    with pytest.raises(CodeGraphError) as error:
        manager.prepare("example/demo", commit)
    assert error.value.kind == "index_mismatch"
    new = CodeGraphIndexManager(
        manager.adapter,
        data_root=manager.data_root,
        projects_dir=manager.projects_dir,
        expected_version="1.2.3",
    )
    assert new.prepare("example/demo", commit, rebuild=True).root == root


def test_external_symlink_checkout_is_rejected(tmp_path) -> None:
    from evaluation.codegraph.models import CodeGraphError

    manager, commit, root = _manager(tmp_path)
    outside = tmp_path / "external"
    root.rename(outside)
    root.symlink_to(outside, target_is_directory=True)
    with pytest.raises(CodeGraphError) as error:
        manager.prepare("example/demo", commit)
    assert error.value.kind == "checkout_error"
    assert not (outside / ".codegraph").exists()


@pytest.mark.parametrize("rebuild", [False, True])
def test_external_database_symlink_rejected_before_native_commands(
    tmp_path, monkeypatch, rebuild
) -> None:
    from evaluation.codegraph.index import CodeGraphIndexManager
    from evaluation.codegraph.models import CodeGraphError

    manager, commit, root = _manager(tmp_path)
    manager.prepare("example/demo", commit)
    sentinel = tmp_path / "external.db"
    sentinel.write_text("preserve")
    database = root / ".codegraph/codegraph.db"
    database.unlink()
    database.symlink_to(sentinel)
    calls = tmp_path / "calls"
    monkeypatch.setenv("CG_CALLS", str(calls))
    fresh = CodeGraphIndexManager(
        manager.adapter,
        data_root=manager.data_root,
        projects_dir=manager.projects_dir,
        expected_version="1.2.3",
    )
    with pytest.raises(CodeGraphError, match="path must be inside"):
        fresh.prepare("example/demo", commit, rebuild=rebuild)
    assert sentinel.read_text() == "preserve"
    invocations = [json.loads(line)[0] for line in calls.read_text().splitlines()]
    assert invocations == ["--version"]


@pytest.mark.parametrize("commit", ["", "../escape", "--help", "g" * 40])
def test_unsafe_commit_never_reaches_repo_cache(tmp_path, commit) -> None:
    from evaluation.codegraph.models import CodeGraphError

    manager, _, _ = _manager(tmp_path)
    with pytest.raises(CodeGraphError) as error:
        manager.prepare("example/demo", commit)
    assert error.value.kind == "input_error"

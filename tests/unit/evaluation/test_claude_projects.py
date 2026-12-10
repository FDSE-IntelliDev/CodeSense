"""Source snapshots must be versioned, complete, immutable and safe to reuse."""

import fcntl
import json
import subprocess
from pathlib import Path

import pytest

from tests.claude_support import git_seed


def setup_manager(tmp_path, monkeypatch, *, include_test_files=True):
    from evaluation.claude import projects

    seed = tmp_path / "seed"
    first, second = git_seed(seed)
    calls = []

    def clone(repo, destination, timeout):
        calls.append(repo)
        subprocess.run(
            ["git", "clone", "--no-checkout", str(seed), str(destination)],
            check=True,
            capture_output=True,
            timeout=timeout,
        )

    monkeypatch.setattr(projects, "_clone", clone)
    data = tmp_path / "claude"
    manager = projects.ClaudeProjectManager(
        data_root=data,
        projects_dir=data / "projects",
        prepare_timeout=10,
        lock_timeout=1,
        include_test_files=include_test_files,
    )
    return manager, first, second, calls


def git(root, *args):
    """Local fixture commands never contact a remote service."""
    return subprocess.check_output(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.invalid",
            *args,
        ],
        stderr=subprocess.PIPE,
        text=True,
    ).strip()


def add_module(root, path, url, pin):
    """Commit a gitlink without checking the child out in the parent fixture."""
    with (root / ".gitmodules").open("a") as stream:
        stream.write(f'[submodule "{path}"]\n path = {path}\n url = {url}\n')
    git(root, "add", ".gitmodules")
    git(root, "update-index", "--add", "--cacheinfo", f"160000,{pin},{path}")
    git(root, "commit", "-qm", "module")
    return git(root, "rev-parse", "HEAD")


@pytest.mark.parametrize("nested", [False, True])
def test_recursive_modules_export_pinned_source_and_reuse(tmp_path, monkeypatch, nested):
    from evaluation.claude import projects
    from evaluation.retrieval_metrics import gold_problems, primary_gold_invalid

    manager, _, _, calls = setup_manager(tmp_path, monkeypatch)
    child = tmp_path / "child"
    first, _ = git_seed(child)
    remotes = {"https://github.com/example/child.git": child}
    child_pin = first
    if nested:
        leaf = tmp_path / "leaf"
        leaf_pin, _ = git_seed(leaf)
        remotes["https://github.com/example/leaf.git"] = leaf
        child_pin = add_module(child, "nested/leaf", "../leaf.git", leaf_pin)
    expected = git(child, "show", f"{child_pin}:src/A.java")
    commit = add_module(tmp_path / "seed", "vendor/dep", "../child.git", child_pin)
    # Default branch changes after the selected parent commit must not change its mapping.
    git(
        tmp_path / "seed",
        "config",
        "--file",
        ".gitmodules",
        "submodule.vendor/dep.url",
        "https://wrong.invalid/latest",
    )
    git(tmp_path / "seed", "commit", "-am", "later URL")
    downloads = []

    def clone(url, destination, timeout):
        downloads.append(url)
        subprocess.run(
            ["git", "clone", "--no-checkout", str(remotes[url]), str(destination)],
            check=True,
            capture_output=True,
            timeout=timeout,
        )

    monkeypatch.setattr(projects, "_clone_submodule", clone)
    info = manager.prepare("example/demo", commit)
    assert (info.root / "vendor/dep/src/A.java").read_text().strip() == expected
    assert info.submodules[0].commit == child_pin
    assert len(info.submodules) == (2 if nested else 1)
    assert not list(info.root.rglob(".git"))
    assert not ((info.root / "vendor/dep/src/A.java").stat().st_mode & 0o222)
    if nested:
        assert (info.root / "vendor/dep/nested/leaf/src/A.java").is_file()
    assert downloads == list(remotes)
    manifest = manager.data_root / ".metadata" / f"example__demo__{commit}.json"
    assert json.loads(manifest.read_text())["schema_version"] == 3
    manager.reset_run_cache()
    assert manager.prepare("example/demo", commit).submodules == info.submodules
    assert downloads == list(remotes)
    assert calls == ["example/demo"]
    answers = [{"file": "vendor/dep/src/A.java", "functions": []}]
    problems = gold_problems({"answer": answers}, info.root)
    assert not primary_gold_invalid(answers, problems)


def test_module_clone_failure_does_not_publish_partial_snapshot(tmp_path, monkeypatch):
    from evaluation.claude import projects
    from evaluation.claude.models import ClaudeError

    manager, _, _, _ = setup_manager(tmp_path, monkeypatch)
    child = tmp_path / "child"
    pin, _ = git_seed(child)
    commit = add_module(tmp_path / "seed", "dep", "https://example.invalid/child.git", pin)
    monkeypatch.setattr(
        projects, "_clone_submodule", lambda *a, **k: (_ for _ in ()).throw(OSError("offline"))
    )
    with pytest.raises(ClaudeError):
        manager.prepare("example/demo", commit)
    assert not (manager.projects_dir / f"example__demo__{commit}").exists()


def test_same_module_pin_is_downloaded_once_at_multiple_paths(tmp_path, monkeypatch):
    from evaluation.claude import projects

    manager, _, _, _ = setup_manager(tmp_path, monkeypatch)
    child = tmp_path / "child"
    pin, _ = git_seed(child)
    add_module(tmp_path / "seed", "a", "../child.git", pin)
    commit = add_module(tmp_path / "seed", "b", "../child.git", pin)
    calls = []

    def clone(url, destination, timeout):
        calls.append(url)
        subprocess.run(
            ["git", "clone", "--no-checkout", str(child), str(destination)],
            check=True,
            capture_output=True,
            timeout=timeout,
        )

    monkeypatch.setattr(projects, "_clone_submodule", clone)
    info = manager.prepare("example/demo", commit)
    assert (info.root / "a/src/A.java").read_bytes() == (info.root / "b/src/A.java").read_bytes()
    assert len(calls) == 1


def test_module_timeout_keeps_prepare_timeout_status(tmp_path, monkeypatch):
    from evaluation.claude import projects
    from evaluation.claude.models import ClaudeError

    manager, first, _, _ = setup_manager(tmp_path, monkeypatch)
    commit = add_module(tmp_path / "seed", "dep", "https://example.invalid/dep", first)

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("git clone", 1)

    monkeypatch.setattr(projects, "_clone_submodule", timeout)
    with pytest.raises(ClaudeError) as captured:
        manager.prepare("example/demo", commit)
    assert captured.value.kind == "prepare_timeout"
    assert not (manager.projects_dir / f"example__demo__{commit}").exists()


def test_old_v1_manifest_without_modules_still_reuses(tmp_path, monkeypatch):
    manager, first, _, calls = setup_manager(tmp_path, monkeypatch)
    info = manager.prepare("example/demo", first)
    manifest = manager.data_root / ".metadata" / f"example__demo__{first}.json"
    body = json.loads(manifest.read_text())
    body["schema_version"] = 1
    body.pop("submodules", None)
    manifest.write_text(json.dumps(body))
    manager.reset_run_cache()
    reused = manager.prepare("example/demo", first)
    assert reused.reused
    assert reused.root == info.root
    assert reused.submodules == ()
    assert calls == ["example/demo"]


def test_v2_manifest_requires_submodule_identity_field(tmp_path, monkeypatch):
    from evaluation.claude.models import ClaudeError

    manager, first, _, calls = setup_manager(tmp_path, monkeypatch)
    manager.prepare("example/demo", first)
    manifest = manager.data_root / ".metadata" / f"example__demo__{first}.json"
    body = json.loads(manifest.read_text())
    del body["submodules"]
    manifest.write_text(json.dumps(body))
    manager.reset_run_cache()
    with pytest.raises(ClaudeError) as captured:
        manager.prepare("example/demo", first)
    assert captured.value.kind == "snapshot_mismatch"
    assert calls == ["example/demo"]


@pytest.mark.parametrize("names", [("caf\u00e9.py", "cafe\u0301.py"), (".GiT/config",)])
def test_export_rejects_filesystem_aliases_before_writing(tmp_path, monkeypatch, names):
    from evaluation.claude import projects
    from evaluation.claude.models import ClaudeError

    oid = "a" * 40
    listing = b"".join(f"100644 blob {oid}\t{name}\0".encode() for name in names)
    monkeypatch.setattr(projects, "_git", lambda *args, **kwargs: listing)

    def batch(argv, *, stdout, **kwargs):
        for object_id in kwargs["input"].splitlines():
            stdout.write(object_id + b" blob 1\nA\n")

    monkeypatch.setattr(projects.subprocess, "run", batch)
    source = tmp_path / "source"
    source.mkdir()
    with pytest.raises(ClaudeError) as captured:
        projects._export(tmp_path, source, "b" * 40, tmp_path, float("inf"))
    assert captured.value.kind == "snapshot_unsupported_content"
    assert not list(source.iterdir())


@pytest.mark.parametrize(
    "field,value", [("path", "../outside"), ("commit", "bad"), ("url", "file:///tmp/dep")]
)
def test_corrupt_module_identity_is_snapshot_mismatch(tmp_path, monkeypatch, field, value):
    from evaluation.claude.models import ClaudeError

    manager, first, _, _ = setup_manager(tmp_path, monkeypatch)
    manager.prepare("example/demo", first)
    manifest = manager.data_root / ".metadata" / f"example__demo__{first}.json"
    body = json.loads(manifest.read_text())
    module = {"path": "src", "url": "https://host/dep", "commit": first}
    module[field] = value
    body["submodules"] = [module]
    manifest.write_text(json.dumps(body))
    manager.reset_run_cache()
    with pytest.raises(ClaudeError) as captured:
        manager.prepare("example/demo", first)
    assert captured.value.kind == "snapshot_mismatch"


def test_download_once_reuse_across_queries_and_runs(tmp_path, monkeypatch):
    from evaluation.claude.projects import ClaudeProjectManager

    manager, first, second, calls = setup_manager(tmp_path, monkeypatch)
    one = manager.prepare("example/demo", first)
    again = manager.prepare("example/demo", first)
    assert one.root == again.root
    assert again.reused
    assert not (one.root / ".git").exists()
    assert (one.root / "notes.txt").read_text() == "tracked source documentation\n"
    assert not (one.root.stat().st_mode & 0o222)
    assert not ((one.root / "src/A.java").stat().st_mode & 0o222)
    fresh = ClaudeProjectManager(
        data_root=manager.data_root,
        projects_dir=manager.projects_dir,
        prepare_timeout=10,
        lock_timeout=1,
        include_test_files=True,
    )
    assert fresh.prepare("example/demo", first).reused
    assert calls == ["example/demo"]
    assert manager.prepare("example/demo", second).root != one.root
    assert calls == ["example/demo", "example/demo"]


def test_changed_snapshot_is_not_overwritten(tmp_path, monkeypatch):
    from evaluation.claude.models import ClaudeError

    manager, first, _, calls = setup_manager(tmp_path, monkeypatch)
    info = manager.prepare("example/demo", first)
    file = info.root / "notes.txt"
    file.chmod(0o644)
    file.write_text("changed")
    manager.reset_run_cache()
    with pytest.raises(ClaudeError) as error:
        manager.prepare("example/demo", first)
    assert error.value.kind == "snapshot_mismatch"
    assert file.read_text() == "changed"
    assert len(calls) == 1


def test_existing_directory_without_manifest_is_rejected(tmp_path, monkeypatch):
    from evaluation.claude.models import ClaudeError

    manager, first, _, calls = setup_manager(tmp_path, monkeypatch)
    (manager.projects_dir / f"example__demo__{first}").mkdir(parents=True)
    with pytest.raises(ClaudeError) as error:
        manager.prepare("example/demo", first)
    assert error.value.kind == "snapshot_mismatch"
    assert calls == []


@pytest.mark.parametrize("repo,commit", [("../bad", "a" * 40), ("owner/repo", "main")])
def test_invalid_identity_does_not_download(tmp_path, monkeypatch, repo, commit):
    from evaluation.claude.models import ClaudeError

    manager, _, _, calls = setup_manager(tmp_path, monkeypatch)
    with pytest.raises(ClaudeError):
        manager.prepare(repo, commit)
    assert calls == []


def test_export_rejects_external_symlink_without_publishing(tmp_path, monkeypatch):
    from evaluation.claude.models import ClaudeError

    manager, _, _, _ = setup_manager(tmp_path, monkeypatch)
    seed = tmp_path / "seed"
    (seed / "outside").symlink_to("../../secret")
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(seed),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-qm",
            "link",
        ],
        check=True,
        capture_output=True,
    )
    commit = subprocess.check_output(
        ["git", "-C", str(seed), "rev-parse", "HEAD"], text=True
    ).strip()
    with pytest.raises(ClaudeError):
        manager.prepare("example/demo", commit)
    assert not (manager.projects_dir / f"example__demo__{commit}").exists()


def test_projects_boundary_itself_cannot_be_an_external_symlink(tmp_path):
    from evaluation.claude.projects import ClaudeProjectManager

    data = tmp_path / "claude"
    outside = tmp_path / "outside"
    data.mkdir()
    outside.mkdir()
    (data / "projects").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        ClaudeProjectManager(
            data_root=data, projects_dir=data / "projects", prepare_timeout=10, lock_timeout=1
        )
    assert not list(outside.iterdir())


@pytest.mark.parametrize("content", ["[]", "null", '"broken"', "1"])
def test_nonobject_manifest_is_a_classified_cache_error(tmp_path, monkeypatch, content):
    from evaluation.claude.models import ClaudeError

    manager, first, _, calls = setup_manager(tmp_path, monkeypatch)
    info = manager.prepare("example/demo", first)
    metadata = manager.data_root / ".metadata" / f"{info.root.name}.json"
    metadata.write_text(content)
    manager.reset_run_cache()
    with pytest.raises(ClaudeError) as error:
        manager.prepare("example/demo", first)
    assert error.value.kind == "snapshot_mismatch"
    assert len(calls) == 1


@pytest.mark.parametrize("kind", ["lfs", "submodule"])
def test_unmaterialized_content_is_not_published_as_complete(tmp_path, monkeypatch, kind):
    from evaluation.claude.models import ClaudeError

    manager, first, _, _ = setup_manager(tmp_path, monkeypatch)
    seed = tmp_path / "seed"
    if kind == "lfs":
        (seed / "large.bin").write_text(
            "version https://git-lfs.github.com/spec/v1\noid sha256:" + "0" * 64 + "\nsize 10\n"
        )
        subprocess.run(["git", "-C", str(seed), "add", "."], check=True, capture_output=True)
    else:
        subprocess.run(
            [
                "git",
                "-C",
                str(seed),
                "update-index",
                "--add",
                "--cacheinfo",
                f"160000,{first},dependency",
            ],
            check=True,
            capture_output=True,
        )
    subprocess.run(
        [
            "git",
            "-C",
            str(seed),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-qm",
            kind,
        ],
        check=True,
        capture_output=True,
    )
    commit = subprocess.check_output(
        ["git", "-C", str(seed), "rev-parse", "HEAD"], text=True
    ).strip()
    with pytest.raises(ClaudeError) as error:
        manager.prepare("example/demo", commit)
    assert error.value.kind == "snapshot_unsupported_content"
    assert not (manager.projects_dir / f"example__demo__{commit}").exists()


def test_locked_revision_does_not_download_or_wait_forever(tmp_path, monkeypatch):
    from evaluation.claude.models import ClaudeError

    manager, first, _, calls = setup_manager(tmp_path, monkeypatch)
    manager.lock_timeout = 0.05
    locks = manager.data_root / ".metadata/locks"
    locks.mkdir(parents=True)
    with (locks / f"example__demo__{first}.lock").open("a+b") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ClaudeError) as error:
            manager.prepare("example/demo", first)
        assert error.value.kind == "lock_timeout"
    assert calls == []


def test_half_published_snapshot_remains_invalid_without_overwrite(tmp_path, monkeypatch):
    from evaluation.claude.models import ClaudeError

    manager, first, _, calls = setup_manager(tmp_path, monkeypatch)
    original = Path.replace

    def interrupted(path, target):
        if path.name == "manifest.json":
            raise OSError("simulated publication interruption")
        return original(path, target)

    monkeypatch.setattr(Path, "replace", interrupted)
    with pytest.raises(ClaudeError):
        manager.prepare("example/demo", first)
    manager.reset_run_cache()
    with pytest.raises(ClaudeError) as error:
        manager.prepare("example/demo", first)
    assert error.value.kind == "snapshot_mismatch"
    assert len(calls) == 1


def test_production_scope_excludes_tests_and_default_ignored_while_reopening_gitignore_vendor(
    tmp_path, monkeypatch
):
    from evaluation.claude import projects
    from evaluation.claude.models import ClaudeError
    from evaluation.claude.projects import (
        SOURCE_SCOPE_POLICY_ALL,
        SOURCE_SCOPE_POLICY_PROD,
        ClaudeProjectManager,
    )

    prod_manager, _, _, _ = setup_manager(tmp_path, monkeypatch, include_test_files=False)
    seed = tmp_path / "seed"
    (seed / "src/app.py").write_text("def run():\n    return 1\n")
    (seed / "src/test_helper.py").write_text("def test_x():\n    assert True\n")
    (seed / "tests").mkdir()
    (seed / "tests/test_app.py").write_text("def test_run():\n    assert True\n")
    (seed / "vendor/third_party").mkdir(parents=True)
    (seed / "vendor/third_party/x.py").write_text("X = 1\n")
    (seed / "docs").mkdir()
    # In-root symlink to a pruned test file should be cleaned up without breaking export.
    (seed / "docs/link_to_test.py").symlink_to("../tests/test_app.py")
    (seed / ".gitignore").write_text("!vendor/infogami/\n")
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "prod fixture")

    infogami = tmp_path / "infogami"
    infogami.mkdir()
    git(infogami, "init", "-q")
    (infogami / "core.py").write_text("def core():\n    return 2\n")
    (infogami / "tests").mkdir()
    (infogami / "tests/test_core.py").write_text("def test_core():\n    assert True\n")
    git(infogami, "add", ".")
    git(infogami, "commit", "-qm", "infogami")
    infogami_pin = git(infogami, "rev-parse", "HEAD")

    excluded_mod = tmp_path / "excluded_mod"
    excluded_mod.mkdir()
    git(excluded_mod, "init", "-q")
    (excluded_mod / "lib.py").write_text("LIB = 1\n")
    git(excluded_mod, "add", ".")
    git(excluded_mod, "commit", "-qm", "excluded_mod")
    excluded_pin = git(excluded_mod, "rev-parse", "HEAD")

    remotes = {
        "https://github.com/example/infogami.git": infogami,
        "https://github.com/example/excluded_mod.git": excluded_mod,
    }
    add_module(seed, "vendor/infogami", "../infogami.git", infogami_pin)
    commit = add_module(seed, "vendor/excluded_mod", "../excluded_mod.git", excluded_pin)

    def clone_sub(url, destination, timeout):
        subprocess.run(
            ["git", "clone", "--no-checkout", str(remotes[url]), str(destination)],
            check=True,
            capture_output=True,
            timeout=timeout,
        )

    monkeypatch.setattr(projects, "_clone_submodule", clone_sub)

    prod = prod_manager.prepare("example/demo", commit)
    assert prod.root.name == f"example__demo__{commit}__prod"
    assert prod.include_test_files is False
    assert prod.source_scope_policy == SOURCE_SCOPE_POLICY_PROD
    assert (prod.root / "src/app.py").is_file()
    assert (prod.root / "vendor/infogami/core.py").is_file()
    assert not (prod.root / "tests").exists()
    assert not (prod.root / "src/test_helper.py").exists()
    assert not (prod.root / "vendor/third_party").exists()
    assert not (prod.root / "vendor/excluded_mod").exists()
    assert not (prod.root / "vendor/infogami/tests").exists()
    assert not (prod.root / "docs/link_to_test.py").exists()
    assert [m.path for m in prod.submodules] == ["vendor/infogami"]
    assert prod.excluded_file_counts["test"] >= 3
    assert prod.excluded_file_counts["default_excluded"] >= 2

    # Fresh manager reuses verified __prod snapshot without re-cloning.
    prod_manager.reset_run_cache()
    reused = prod_manager.prepare("example/demo", commit)
    assert reused.reused and reused.root == prod.root
    assert reused.excluded_file_counts == prod.excluded_file_counts

    # Full-tracked manager uses separate directory and preserves all files.
    all_manager = ClaudeProjectManager(
        data_root=prod_manager.data_root,
        projects_dir=prod_manager.projects_dir,
        prepare_timeout=10,
        lock_timeout=1,
        include_test_files=True,
    )
    full = all_manager.prepare("example/demo", commit)
    assert full.root.name == f"example__demo__{commit}"
    assert full.root != prod.root
    assert full.source_scope_policy == SOURCE_SCOPE_POLICY_ALL
    assert (full.root / "tests/test_app.py").is_file()
    assert (full.root / "vendor/third_party/x.py").is_file()
    assert (full.root / "vendor/excluded_mod/lib.py").is_file()

    # Tampered __prod manifest (legacy v2 or mismatched include_test_files) is rejected.
    manifest = prod_manager.data_root / ".metadata" / f"{prod.root.name}.json"
    body = json.loads(manifest.read_text())
    body["include_test_files"] = True
    manifest.write_text(json.dumps(body))
    prod_manager.reset_run_cache()
    with pytest.raises(ClaudeError) as mismatch:
        prod_manager.prepare("example/demo", commit)
    assert mismatch.value.kind == "snapshot_mismatch"

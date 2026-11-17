"""Source snapshots must be versioned, complete, immutable and safe to reuse."""

import fcntl
import subprocess
from pathlib import Path

import pytest

from tests.claude_support import git_seed


def setup_manager(tmp_path, monkeypatch):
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
        data_root=data, projects_dir=data / "projects", prepare_timeout=10, lock_timeout=1
    )
    return manager, first, second, calls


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

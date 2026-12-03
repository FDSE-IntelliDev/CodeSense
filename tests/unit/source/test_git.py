"""Optional metadata and transport handling do not gate filesystem indexing."""

import subprocess

import pytest

from codesense.lang.python import PythonLanguage
from codesense.source.discovery import discover_sources, source_spec
from codesense.source.git import (
    GitClient,
    SubmoduleRef,
    read_git_context,
    read_submodules,
    resolve_submodule_url,
)
from codesense.source.models import SourcePolicy
from codesense.text.corpus import source_files

from .conftest import git


def test_context_mismatch_precedes_rule_reads(tmp_path, monkeypatch):
    from codesense.source.git import GitContextMismatchError, GitResult

    child = tmp_path / "vendor/dep"
    child.mkdir(parents=True)
    (child / ".git").write_text("broken")
    calls = []

    def run(self, root, args, *, timeout):
        calls.append(tuple(args))
        assert tuple(args) == ("rev-parse", "--show-toplevel")
        return GitResult((), 0, str(tmp_path).encode(), b"")

    monkeypatch.setattr(GitClient, "run", run)
    with pytest.raises(GitContextMismatchError) as captured:
        read_git_context(child, client=GitClient(), timeout=1, expected_worktree=child)
    assert captured.value.expected == child
    assert captured.value.actual == tmp_path
    assert len(calls) == 1


def test_root_and_nested_context_roles_do_not_share_cache(tmp_path):
    from codesense.source.git import GitContextMismatchError

    git(tmp_path, "init")
    child = tmp_path / "child"
    child.mkdir()
    (child / ".git").mkdir()
    assert read_git_context(child, client=GitClient(), timeout=5).worktree == tmp_path
    with pytest.raises(GitContextMismatchError):
        read_git_context(child, client=GitClient(), timeout=5, expected_worktree=child)


@pytest.mark.parametrize("local_path", ["", ".", "../outside", "/tmp/outside"])
def test_invalid_gitlink_path_uses_same_validation_as_declaration(tmp_path, local_path):
    from codesense.source.git import GitResult

    git(tmp_path, "init")

    class Client(GitClient):
        def run(self, root, args, *, timeout):
            if args[0] == "ls-files":
                return GitResult((), 0, f"160000 {'0' * 40} 0\t{local_path}\0".encode(), b"")
            return super().run(root, args, timeout=timeout)

    client = Client()
    context = read_git_context(tmp_path, client=client, timeout=5)
    refs, notes = read_submodules(tmp_path, context, client=client, timeout=5)
    assert refs == ()
    assert len(notes) == 1
    assert notes[0].code == "invalid_submodule_path"


def test_missing_git_returns_none_and_keeps_local_discovery(tmp_path, monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "Popen", missing)
    assert read_git_context(tmp_path, client=GitClient(), timeout=1) is None
    (tmp_path / "main.py").write_text("source")
    inventory = discover_sources(tmp_path, (source_spec(PythonLanguage()),), policy=SourcePolicy())
    assert [f.path for f in inventory.files] == ["main.py"]
    assert list(source_files(tmp_path, PythonLanguage())) == [tmp_path / "main.py"]


def test_optional_git_timeout_does_not_block_local_scan(tmp_path, monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("git", 1)

    monkeypatch.setattr("codesense.source.git.GitClient.run", timeout)
    (tmp_path / "main.py").write_text("source")
    result = discover_sources(tmp_path, (source_spec(PythonLanguage()),), policy=SourcePolicy())
    assert [f.path for f in result.files] == ["main.py"]
    assert result.report.diagnostics[0].code == "git_metadata_failed"


def test_empty_git_repository_is_normal(tmp_path):
    git(tmp_path, "init")
    assert read_git_context(tmp_path, client=GitClient(), timeout=5).worktree == tmp_path


def test_pin_comes_from_gitlink_not_latest_remote(git_tree):
    client = GitClient(allow_file_transport=True)
    context = read_git_context(git_tree.root, client=client, timeout=5)
    refs, diagnostics = read_submodules(git_tree.root, context, client=client, timeout=5)
    assert diagnostics == ()
    assert [(r.local_path, r.path, r.expected_commit) for r in refs] == [
        ("vendor/dependency", "vendor/dependency", git_tree.child_pin)
    ]
    assert refs[0].url == str(git_tree.child_remote)


@pytest.mark.parametrize(
    "base,expected",
    [
        ("https://host/org/main.git", "https://host/org/dep.git"),
        ("ssh://git@host/org/main.git", "ssh://git@host/org/dep.git"),
        ("git@host:org/main.git", "git@host:org/dep.git"),
        ("/local/org/main.git", "/local/org/dep.git"),
    ],
)
def test_relative_url_uses_git_directory_semantics(base, expected):
    assert resolve_submodule_url("../dep.git", base) == expected


@pytest.mark.parametrize("url", ["https://", "ssh://", "git://", "https://host:invalid/repo"])
def test_incomplete_network_url_is_not_usable_metadata(url):
    with pytest.raises(ValueError):
        resolve_submodule_url(url, None)


def test_relative_url_without_remote_is_not_guessed():
    with pytest.raises(ValueError):
        resolve_submodule_url("../dep.git", None)


def test_subdirectory_inherits_anchored_rules(tmp_path):
    git(tmp_path, "init")
    root = tmp_path / "packages/app"
    (root / "vendor/infogami").mkdir(parents=True)
    (root / "vendor/other").mkdir()
    (root / "vendor/infogami/core.py").write_text("source")
    (root / "vendor/other/core.py").write_text("source")
    (root / "generated.py").write_text("source")
    (tmp_path / ".gitignore").write_text(
        "/packages/app/vendor/*\n!/packages/app/vendor/infogami/\n"
    )
    (tmp_path / ".git/info/exclude").write_text("/packages/app/generated.py\n")
    result = discover_sources(root, (source_spec(PythonLanguage()),), policy=SourcePolicy())
    assert [f.path for f in result.files] == ["vendor/infogami/core.py"]


def test_detached_head_origin_resolves_relative_urls(git_tree):
    git(git_tree.root, "checkout", "--detach")
    client = GitClient(allow_file_transport=True)
    context = read_git_context(git_tree.root, client=client, timeout=5)
    refs, _ = read_submodules(git_tree.root, context, client=client, timeout=5)
    assert refs[0].url == str(git_tree.child_remote)


def test_unresolved_relative_url_is_empty_with_one_root_cause(git_tree):
    git(git_tree.root, "remote", "remove", "origin")
    client = GitClient()
    context = read_git_context(git_tree.root, client=client, timeout=5)
    refs, notes = read_submodules(git_tree.root, context, client=client, timeout=5)
    assert refs[0].url == ""
    assert len(notes) == 1
    assert notes[0].code == "metadata_insufficient"
    assert "relative" in notes[0].message


def test_unsafe_transport_rejected_before_initialization(git_tree):
    client = GitClient()
    context = read_git_context(git_tree.root, client=client, timeout=5)
    refs, _ = read_submodules(git_tree.root, context, client=client, timeout=5)
    with pytest.raises(ValueError, match="transport"):
        client.initialize_submodule(refs[0], timeout=5)


def test_timeout_cleans_child_and_reports_partial_output(tmp_path):
    client = GitClient()
    with pytest.raises(subprocess.TimeoutExpired):
        client.run(tmp_path, ("-c", "alias.slow=!sleep 5", "slow"), timeout=0.05)


def test_remote_helper_url_rejected_before_git(tmp_path, monkeypatch):
    client = GitClient()
    monkeypatch.setattr(client, "run", lambda *a, **k: pytest.fail("unvalidated remote helper"))
    with pytest.raises(ValueError, match="transport"):
        client.initialize_submodule(
            SubmoduleRef(tmp_path, "dep", "dep", "0" * 40, "custom-helper::payload"), timeout=1
        )

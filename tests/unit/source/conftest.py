"""Git fixtures are local, pinned and never use the network or global configuration."""

import os
import shutil
import subprocess
from dataclasses import dataclass

import pytest


@pytest.fixture(autouse=True)
def isolated_git_config(tmp_path, monkeypatch):
    """Host ignore and identity configuration must not alter local fixtures."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


def git(root, *args):
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "protocol.file.allow=always",
            "-C",
            str(root),
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@dataclass(frozen=True)
class GitFixture:
    root: object
    child_pin: str
    child_next: str
    child_remote: object


@pytest.fixture
def git_tree(tmp_path):
    if not shutil.which("git"):
        pytest.skip("Git fixture requires git")
    child = tmp_path / "child"
    child.mkdir()
    git(child, "init")
    (child / "core.py").write_text("def dependency(): pass\n")
    git(child, "add", ".")
    git(child, "commit", "-m", "pin")
    pin = git(child, "rev-parse", "HEAD")
    remote = tmp_path / "child.git"
    git(tmp_path, "clone", "--bare", str(child), str(remote))
    parent = tmp_path / "parent"
    parent.mkdir()
    git(parent, "init")
    git(parent, "remote", "add", "origin", str(tmp_path / "parent.git"))
    (parent / "main.py").write_text("def main(): pass\n")
    git(parent, "submodule", "add", "../child.git", "vendor/dependency")
    git(parent, "add", ".")
    git(parent, "commit", "-m", "parent")
    git(tmp_path, "clone", "--bare", str(parent), str(tmp_path / "parent.git"))
    root = tmp_path / "checkout"
    git(tmp_path, "clone", str(tmp_path / "parent.git"), str(root))
    (child / "next.py").write_text("def next_version(): pass\n")
    git(child, "add", ".")
    git(child, "commit", "-m", "next")
    next_commit = git(child, "rev-parse", "HEAD")
    git(child, "push", str(remote), "HEAD")
    return GitFixture(root, pin, next_commit, remote)

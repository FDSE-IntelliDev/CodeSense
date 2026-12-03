"""Submodule transport policy and pinned metadata parsing stay independent of agent tools."""

import pytest

from evaluation.claude.models import ClaudeError
from evaluation.claude.submodules import clone_submodule, read_submodule_urls, resolve_module_url


@pytest.mark.parametrize(
    "parent,expected",
    [
        ("https://host/org/main.git", "https://host/org/dep.git"),
        ("ssh://git@host/org/main.git", "ssh://git@host/org/dep.git"),
        ("git@host:org/main.git", "git@host:org/dep.git"),
    ],
)
def test_relative_module_url(parent, expected):
    assert resolve_module_url("../dep.git", parent) == expected


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/dep",
        "/tmp/dep",
        "ext::command",
        "helper::command",
        "https://",
        "https://host:bad/repo",
    ],
)
def test_unsafe_transport_is_rejected_before_process(tmp_path, monkeypatch, url):
    monkeypatch.setattr(
        "evaluation.claude.submodules.subprocess.run",
        lambda *a, **k: pytest.fail("unexpected process"),
    )
    with pytest.raises(ClaudeError):
        clone_submodule(url, tmp_path / "clone", 1)


def test_gitmodules_does_not_enable_config_includes(tmp_path):
    (tmp_path / "outside").write_text('[submodule "dep"]\n url = https://wrong.invalid/dep\n')
    source = tmp_path / "source"
    source.mkdir()
    (source / ".gitmodules").write_text(
        '[submodule "dep"]\n path = dep\n url = https://host/dep\n[include]\n path = ../outside\n'
    )
    assert read_submodule_urls(source, ("dep",), 2) == {"dep": "https://host/dep"}

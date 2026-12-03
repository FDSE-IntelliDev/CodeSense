"""Only selected, empty submodule paths may be populated."""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from codesense.lang.java import JavaLanguage
from codesense.lang.python import PythonLanguage
from codesense.source.discovery import source_spec
from codesense.source.git import GitClient, GitResult, SubmoduleRef
from codesense.source.models import SourceDiagnostic, SourcePolicy
from codesense.source.prepare import prepare_sources

from .conftest import git


def prepare(root, **kwargs):
    return prepare_sources(
        root, tuple(map(source_spec, (PythonLanguage(), JavaLanguage()))), **kwargs
    )


def test_multilanguage_default_does_not_fetch_vendor(git_tree, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("excluded module was initialized")

    monkeypatch.setattr(GitClient, "initialize_submodule", unexpected)
    inventory = prepare(git_tree.root, policy=SourcePolicy())
    assert [f.path for f in inventory.files] == ["main.py"]
    assert inventory.report.modules[0].status == "excluded"


def test_allowed_module_is_fetched_at_recorded_pin(git_tree):
    (git_tree.root / ".gitignore").write_text("vendor/*\n!vendor/dependency/\n")
    result = prepare(
        git_tree.root, policy=SourcePolicy(), client=GitClient(allow_file_transport=True)
    )
    assert {f.path for f in result.files} == {"main.py", "vendor/dependency/core.py"}
    assert result.report.modules[0].actual_commit == git_tree.child_pin
    assert not any(d.is_gap for d in result.report.diagnostics)


@pytest.mark.parametrize("entry", [".git", ".hidden", "user.py"])
def test_nonempty_module_is_never_initialized(git_tree, monkeypatch, entry):
    root = git_tree.root
    (root / ".gitignore").write_text("!vendor/\n")
    (root / "vendor/dependency" / entry).write_text("local")

    def unexpected(*args, **kwargs):
        pytest.fail("nonempty directory was overwritten")

    monkeypatch.setattr(GitClient, "initialize_submodule", unexpected)
    result = prepare(root, policy=SourcePolicy())
    if entry == "user.py":
        assert "vendor/dependency/user.py" in {f.path for f in result.files}
    assert (root / "vendor/dependency" / entry).read_text() == "local"


@pytest.mark.parametrize("has_content", [False, True])
def test_broken_git_gap_depends_on_local_content(git_tree, has_content):
    root = git_tree.root
    (root / ".gitignore").write_text("!vendor/\n")
    (root / "vendor/dependency/.git").write_text("broken")
    if has_content:
        (root / "vendor/dependency/core.py").write_text("source")
    events = []
    result = prepare(root, policy=SourcePolicy(), progress=events.append)
    notes = [d for d in result.report.diagnostics if d.path == "vendor/dependency"]
    assert len(notes) == 1
    assert notes[0].code == "blocked_local_state"
    assert notes[0].is_gap == (not has_content)
    assert tuple(events) == result.report.diagnostics


@pytest.mark.parametrize("max_depth", [1, 8])
def test_prepare_defers_mismatch_until_module_identity_known(git_tree, max_depth):
    root = git_tree.root
    (root / ".gitignore").write_text("!vendor/\n")
    child = root / "vendor/dependency"
    git(child.parent, "init", str(child))
    (child / "core.py").write_text("source")
    (child / ".gitmodules").write_text(
        '[submodule "nested"]\n path = nested\n url = https://example.invalid/dep\n'
    )
    (child / "nested").mkdir()
    (child / "nested/.git").write_text("broken")
    (child / "ordinary").mkdir()
    (child / "ordinary/.git").write_text("broken")
    events = []
    result = prepare(
        root, policy=SourcePolicy(submodules="local", max_depth=max_depth), progress=events.append
    )
    notes = {
        d.path: d
        for d in result.report.diagnostics
        if d.code in ("blocked_local_state", "git_context_mismatch")
    }
    assert notes["vendor/dependency/nested"].code == "blocked_local_state"
    assert notes["vendor/dependency/ordinary"].code == "git_context_mismatch"
    assert tuple(events) == result.report.diagnostics
    assert len(notes) == 2


@pytest.mark.parametrize("limit", ["depth", "budget"])
def test_deferred_mismatch_is_flushed_on_preparation_limit(git_tree, monkeypatch, limit):
    root = git_tree.root
    (root / ".gitignore").write_text("!vendor/\n")
    child = root / "vendor/dependency"
    git(child.parent, "init", str(child))
    (child / "core.py").write_text("source")
    (child / ".gitmodules").write_text(
        '[submodule "nested"]\n path = nested\n url = https://example.invalid/dep\n'
    )
    (child / "nested").mkdir()
    (child / "nested/.git").write_text("broken")
    original = GitClient.run

    def run(self, repo, args, *, timeout):
        if limit == "budget" and repo == child and args == ("rev-parse", "HEAD"):
            raise subprocess.TimeoutExpired("metadata budget exhausted", timeout)
        return original(self, repo, args, timeout=timeout)

    monkeypatch.setattr(GitClient, "run", run)
    events = []
    result = prepare(
        root, policy=SourcePolicy(submodules="local", max_depth=1), progress=events.append
    )
    notes = [d for d in result.report.diagnostics if d.path == "vendor/dependency/nested"]
    assert len(notes) == 1
    assert notes[0].code == ("blocked_local_state" if limit == "depth" else "git_context_mismatch")
    assert notes[0].is_gap
    assert "vendor/dependency/core.py" in {file.path for file in result.files}
    assert tuple(events) == result.report.diagnostics


def test_fetch_failure_keeps_main_and_reports_module(git_tree, monkeypatch):
    (git_tree.root / ".gitignore").write_text("!vendor/\n")
    monkeypatch.setattr(
        GitClient,
        "initialize_submodule",
        lambda *a, **k: GitResult((), 128, b"", b"Could not resolve host: example.invalid"),
    )
    result = prepare(
        git_tree.root, policy=SourcePolicy(), client=GitClient(allow_file_transport=True)
    )
    assert [f.path for f in result.files] == ["main.py"]
    failure = next(d for d in result.report.diagnostics if d.is_gap)
    assert (failure.path, failure.stage, failure.expected_commit, failure.returncode) == (
        "vendor/dependency",
        "fetch",
        git_tree.child_pin,
        128,
    )
    assert failure.code == "network_unreachable"


def module_refs(root, monkeypatch, urls, *, notes=()):
    """Inject metadata only; actual preparation and transport policy remain real."""
    git(root, "init")
    (root / "main.py").write_text("source")
    refs = tuple(SubmoduleRef(root, name, name, "0" * 40, url) for name, url in urls)
    monkeypatch.setattr("codesense.source.prepare.read_submodules", lambda *a, **k: (refs, notes))
    return refs


@pytest.mark.parametrize("bad_url", ["ext::command", "file:///tmp/not-allowed"])
def test_transport_denied_does_not_consume_slot(tmp_path, monkeypatch, bad_url):
    module_refs(tmp_path, monkeypatch, (("a", bad_url), ("b", "https://example.invalid/b.git")))
    calls = []

    def initialize(self, ref, *, timeout):
        calls.append(ref.path)
        return GitResult((), 128, b"", b"fixture failure")

    monkeypatch.setattr(GitClient, "initialize_submodule", initialize)
    events = []
    result = prepare(tmp_path, policy=SourcePolicy(max_modules=1), progress=events.append)
    assert calls == ["b"]
    assert result.report.modules[0].status == "preparation_blocked"
    assert result.report.diagnostics[0].code == "transport_denied"
    assert tuple(events) == result.report.diagnostics


def test_incomplete_network_url_does_not_consume_slot(tmp_path, monkeypatch):
    module_refs(tmp_path, monkeypatch, (("a", "https://"), ("b", "https://example.invalid/b")))
    calls = []

    def initialize(self, ref, *, timeout):
        calls.append(ref.path)
        return GitResult((), 128, b"", b"fixture failure")

    monkeypatch.setattr(GitClient, "initialize_submodule", initialize)
    result = prepare(tmp_path, policy=SourcePolicy(max_modules=1))
    assert calls == ["b"]
    assert result.report.modules[0].status == "metadata_insufficient"
    assert result.report.modules[0].url == ""
    assert result.report.diagnostics[0].code == "metadata_insufficient"


def test_all_languages_reject_module_before_preparation(tmp_path, monkeypatch):
    module_refs(
        tmp_path,
        monkeypatch,
        (("example", "https://example.invalid/a"), ("b", "https://example.invalid/b")),
    )
    calls = []

    def initialize(self, ref, *, timeout):
        calls.append(ref.path)
        return GitResult((), 128, b"", b"fixture failure")

    monkeypatch.setattr(GitClient, "initialize_submodule", initialize)
    result = prepare_sources(
        tmp_path, (source_spec(JavaLanguage()),), policy=SourcePolicy(max_modules=1)
    )
    assert calls == ["b"]
    assert result.report.modules[0].status == "excluded"
    assert not any(d.path == "example" and d.is_gap for d in result.report.diagnostics)


def test_unresolved_relative_url_does_not_consume_module_slot(tmp_path, monkeypatch):
    note = SourceDiagnostic("a", "metadata", "metadata_insufficient", "relative URL has no remote")
    module_refs(
        tmp_path, monkeypatch, (("a", ""), ("b", "https://example.invalid/b.git")), notes=(note,)
    )
    calls = []

    def initialize(self, ref, *, timeout):
        calls.append(ref.path)
        return GitResult((), 128, b"", b"fixture failure")

    monkeypatch.setattr(GitClient, "initialize_submodule", initialize)
    result = prepare(tmp_path, policy=SourcePolicy(max_modules=1))
    assert calls == ["b"]
    notes = [d for d in result.report.diagnostics if d.path == "a"]
    assert len(notes) == 1
    assert notes[0].is_gap
    assert "relative" in notes[0].message


@pytest.mark.parametrize(
    "mode,present,expected_code",
    [
        ("fetch", False, "metadata_insufficient"),
        ("local", False, "missing_local"),
        ("fetch", True, "metadata_insufficient"),
    ],
)
def test_module_diagnostics_follow_local_facts(tmp_path, monkeypatch, mode, present, expected_code):
    note = SourceDiagnostic("a", "metadata", "metadata_insufficient", "missing URL")
    module_refs(tmp_path, monkeypatch, (("a", ""),), notes=(note,))
    if present:
        (tmp_path / "a").mkdir()
        (tmp_path / "a/core.py").write_text("source")
    monkeypatch.setattr(
        GitClient, "initialize_submodule", lambda *a, **k: pytest.fail("unexpected fetch")
    )
    events = []
    result = prepare(tmp_path, policy=SourcePolicy(submodules=mode), progress=events.append)
    assert len(result.report.diagnostics) == 1
    assert result.report.diagnostics[0].code == expected_code
    assert result.report.diagnostics[0].is_gap == (not present)
    assert tuple(events) == result.report.diagnostics


def test_read_failure_does_not_escape_diagnostic_finalization(tmp_path, monkeypatch):
    import codesense.source.prepare as preparation

    note = SourceDiagnostic("a", "metadata", "metadata_insufficient", "missing URL")
    module_refs(tmp_path, monkeypatch, (("a", ""),), notes=(note,))

    def denied(path):
        raise PermissionError("cannot inspect module directory")

    monkeypatch.setattr(preparation, "_missing", denied)
    events = []
    result = prepare(tmp_path, policy=SourcePolicy(), progress=events.append)
    assert {file.path for file in result.files} == {"main.py"}
    assert any(d.code == "read_failed" and d.is_gap for d in result.report.diagnostics)
    assert tuple(events) == result.report.diagnostics


def test_lock_recheck_does_not_consume_slot(tmp_path, monkeypatch):
    import codesense.source.prepare as preparation

    module_refs(
        tmp_path,
        monkeypatch,
        (("a", "https://example.invalid/a"), ("b", "https://example.invalid/b")),
    )
    original = preparation._initialize
    calls = []

    def initialize(root, ref, client, policy, deadline):
        if ref.path == "a":
            (root / "a").mkdir()
            (root / "a/core.py").write_text("source")
        return original(root, ref, client, policy, deadline)

    def git_initialize(self, ref, *, timeout):
        calls.append(ref.path)
        return GitResult((), 128, b"", b"fixture failure")

    monkeypatch.setattr(preparation, "_initialize", initialize)
    monkeypatch.setattr(GitClient, "initialize_submodule", git_initialize)
    result = prepare(tmp_path, policy=SourcePolicy(max_modules=1))
    assert calls == ["b"]
    assert "a/core.py" in {file.path for file in result.files}


@pytest.mark.parametrize("started", [False, True])
def test_timeout_preserves_started_flag(tmp_path, monkeypatch, started):
    from filelock import Timeout

    import codesense.source.prepare as preparation

    module_refs(tmp_path, monkeypatch, (("a", "https://example.invalid/a"),))
    if started:

        def fail(*args, **kwargs):
            raise subprocess.TimeoutExpired("git", 1)

        monkeypatch.setattr(GitClient, "initialize_submodule", fail)
    else:

        class Locked:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                raise Timeout("fixture.lock")

            def __exit__(self, *args):
                pass

        monkeypatch.setattr(preparation, "FileLock", Locked)
    events = []
    result = prepare(tmp_path, policy=SourcePolicy(), progress=events.append)
    assert result.report.modules[0].status == ("fetch_failed" if started else "preparation_blocked")
    assert result.report.diagnostics[0].code == "prepare_timeout"
    assert tuple(events) == result.report.diagnostics


def test_retry_counts_module_once(tmp_path, monkeypatch):
    module_refs(
        tmp_path,
        monkeypatch,
        (("a", "https://example.invalid/a"), ("b", "https://example.invalid/b")),
    )
    calls = []

    def initialize(self, ref, *, timeout):
        calls.append(ref.path)
        return GitResult((), 128 if len(calls) == 1 else 0, b"", b"network failure")

    monkeypatch.setattr(GitClient, "initialize_submodule", initialize)
    result = prepare(tmp_path, policy=SourcePolicy(max_modules=1, retries=1))
    assert calls == ["a", "a"]
    assert result.report.modules[1].status == "preparation_limit"


def test_prepare_does_not_seed_parent_rules_as_child(git_tree, monkeypatch):
    root = git_tree.root
    (root / ".gitignore").write_text("vendor/*\n!vendor/dependency/\n")
    forbidden = root / "vendor/.gitignore"
    forbidden.write_text("!other/\n")
    (root / "vendor/dependency/.git").mkdir()
    (root / "vendor/other").mkdir()
    (root / "vendor/other/core.py").write_text("source")
    original = Path.read_text

    def read(path, *args, **kwargs):
        assert path != forbidden, "traversal-only ignore was loaded via metadata"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    result = prepare(root, policy=SourcePolicy(submodules="local"))
    assert {f.path for f in result.files} == {"main.py"}
    assert [d.code for d in result.report.diagnostics] == ["blocked_local_state"]


def test_local_and_ignore_modes_never_initialize(git_tree, monkeypatch):
    (git_tree.root / ".gitignore").write_text("!vendor/\n")
    monkeypatch.setattr(GitClient, "initialize_submodule", lambda *a, **k: pytest.fail("network"))
    local = prepare(git_tree.root, policy=SourcePolicy(submodules="local"))
    assert local.report.modules[0].status == "missing_local"
    assert any(d.is_gap for d in local.report.diagnostics)
    ignored = prepare(git_tree.root, policy=SourcePolicy(submodules="ignore"))
    assert ignored.report.modules[0].status == "excluded"
    assert not any(d.is_gap for d in ignored.report.diagnostics)


def test_nested_boundary_does_not_download_siblings(git_tree, monkeypatch):
    root = git_tree.root / "src"
    root.mkdir()
    (root / "main.py").write_text("source")
    monkeypatch.setattr(GitClient, "initialize_submodule", lambda *a, **k: pytest.fail("sibling"))
    assert [f.path for f in prepare(root, policy=SourcePolicy()).files] == ["main.py"]


def test_plain_directory_with_no_git_is_complete_local_inventory(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "")
    (tmp_path / "main.py").write_text("source")
    result = prepare(tmp_path, policy=SourcePolicy())
    assert [f.path for f in result.files] == ["main.py"]
    assert result.report.diagnostics == ()


def test_initialized_module_preserves_different_head_and_dirty_source(git_tree, monkeypatch):
    (git_tree.root / ".gitignore").write_text("!vendor/\n")
    prepare(git_tree.root, policy=SourcePolicy(), client=GitClient(allow_file_transport=True))
    module = git_tree.root / "vendor/dependency"
    git(module, "checkout", "--detach", git_tree.child_next)
    (module / "core.py").write_text("def local_change(): pass\n")
    monkeypatch.setattr(GitClient, "initialize_submodule", lambda *a, **k: pytest.fail("reset"))
    result = prepare(git_tree.root, policy=SourcePolicy())
    assert result.report.modules[0].actual_commit == git_tree.child_next
    assert result.report.modules[0].dirty
    assert (module / "core.py").read_text() == "def local_change(): pass\n"


def test_module_info_rules_apply_equally_before_and_after_initialization(git_tree):
    from pathlib import Path

    class Client(GitClient):
        def initialize_submodule(self, ref, *, timeout):
            result = super().initialize_submodule(ref, timeout=timeout)
            child = ref.parent / ref.local_path
            info = Path(git(child, "rev-parse", "--git-path", "info/exclude"))
            if not info.is_absolute():
                info = child / info
            info.write_text("core.py\n")
            return result

    (git_tree.root / ".gitignore").write_text("!vendor/\n")
    for _ in range(2):
        result = prepare(
            git_tree.root, policy=SourcePolicy(), client=Client(allow_file_transport=True)
        )
        assert "vendor/dependency/core.py" not in {f.path for f in result.files}


def test_metadata_only_declaration_reports_missing_pin(tmp_path):
    git(tmp_path, "init")
    (tmp_path / "main.py").write_text("source")
    (tmp_path / ".gitmodules").write_text(
        '[submodule "dep"]\n path = dep\n url = https://example.invalid/dep.git\n'
    )
    result = prepare(tmp_path, policy=SourcePolicy())
    assert [f.path for f in result.files] == ["main.py"]
    assert any(
        d.path == "dep" and d.code == "metadata_insufficient" for d in result.report.diagnostics
    )


@pytest.mark.parametrize("mode", ["fetch", "local", "ignore"])
@pytest.mark.parametrize("bad_path", [".", "", "../outside", "/tmp/outside"])
def test_invalid_module_path_never_excludes_root(tmp_path, mode, bad_path):
    git(tmp_path, "init")
    (tmp_path / "main.py").write_text("source")
    (tmp_path / ".gitmodules").write_text(
        f'[submodule "bad"]\n path = {bad_path}\n url = https://example.invalid/bad\n'
    )
    result = prepare(tmp_path, policy=SourcePolicy(submodules=mode))
    assert "main.py" in {f.path for f in result.files}
    notes = [n for n in result.report.diagnostics if n.code == "invalid_submodule_path"]
    assert len(notes) == 1
    assert not result.report.modules


@pytest.mark.parametrize("initialized", [False, True])
def test_valid_module_equal_to_selected_root_is_not_nested_ref(git_tree, initialized):
    if initialized:
        git(git_tree.root, "submodule", "update", "--init")
    selected_root = git_tree.root / "vendor/dependency"
    result = prepare(selected_root, policy=SourcePolicy(submodules="ignore"))
    assert not result.report.modules
    assert not any(n.code == "invalid_submodule_path" for n in result.report.diagnostics)
    assert ("core.py" in {f.path for f in result.files}) == initialized


def test_progress_callback_receives_local_discovery_failures(tmp_path):
    (tmp_path / "loop.py").symlink_to("loop.py")
    (tmp_path / "main.py").write_text("source")
    seen = []
    result = prepare(tmp_path, policy=SourcePolicy(submodules="local"), progress=seen.append)
    assert tuple(seen) == result.report.diagnostics
    assert seen[0].path == "loop.py"


def test_concurrent_prepare_rescans_module_filled_by_other_writer(git_tree, monkeypatch):
    import codesense.source.prepare as preparation

    (git_tree.root / ".gitignore").write_text("!vendor/\n")
    barrier = Barrier(2)
    original = preparation._initialize

    def synchronized(*args, **kwargs):
        barrier.wait(timeout=10)
        return original(*args, **kwargs)

    monkeypatch.setattr(preparation, "_initialize", synchronized)

    def worker(_):
        return prepare(
            git_tree.root, policy=SourcePolicy(), client=GitClient(allow_file_transport=True)
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(worker, range(2)))
    assert all("vendor/dependency/core.py" in {f.path for f in result.files} for result in results)


def test_separate_processes_share_the_preparation_lock(git_tree):
    (git_tree.root / ".gitignore").write_text("!vendor/\n")
    script = """
import sys, time
from pathlib import Path
import codesense.source.prepare as preparation
from codesense.lang.python import PythonLanguage
from codesense.source.discovery import source_spec
from codesense.source.models import SourcePolicy
from codesense.source.git import GitClient
root = Path(sys.argv[1])
original = preparation._initialize
def initialize(*args, **kwargs):
    (root.parent / ('ready-' + sys.argv[2])).touch()
    deadline = time.monotonic() + 10
    while not all((root.parent / ('ready-' + name)).exists() for name in ('a', 'b')):
        if time.monotonic() > deadline:
            raise RuntimeError('barrier timeout')
        time.sleep(0.01)
    return original(*args, **kwargs)
preparation._initialize = initialize
result = preparation.prepare_sources(root, (source_spec(PythonLanguage()),),
    policy=SourcePolicy(), client=GitClient(allow_file_transport=True))
assert 'vendor/dependency/core.py' in {file.path for file in result.files}
assert not any(d.is_gap for d in result.report.diagnostics)
"""
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(git_tree.root), name],
            cwd=Path(__file__).resolve().parents[3],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for name in ("a", "b")
    ]
    try:
        for process in processes:
            stdout, stderr = process.communicate(timeout=25)
            assert process.returncode == 0, (stdout, stderr)
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)


@pytest.mark.parametrize("depth,limit,has_leaf", [(8, 64, True), (1, 64, False), (8, 1, False)])
def test_nested_modules_keep_prefixes_and_respect_limits(
    git_tree, tmp_path, depth, limit, has_leaf
):
    grand = tmp_path / "grand"
    grand.mkdir()
    git(grand, "init")
    (grand / "leaf.py").write_text("def leaf(): pass\n")
    git(grand, "add", ".")
    git(grand, "commit", "-m", "leaf")
    git(tmp_path, "clone", "--bare", str(grand), str(tmp_path / "grand.git"))
    child = tmp_path / "nested-child"
    git(tmp_path, "clone", str(git_tree.child_remote), str(child))
    git(child, "checkout", "--detach", git_tree.child_pin)
    git(child, "submodule", "add", "../grand.git", "nested/leaf")
    git(child, "commit", "-am", "nested")
    pin = git(child, "rev-parse", "HEAD")
    git(child, "push", "origin", "HEAD:refs/heads/nested")
    git(git_tree.root, "update-index", "--cacheinfo", "160000", pin, "vendor/dependency")
    (git_tree.root / ".gitignore").write_text("!vendor/\n")
    result = prepare(
        git_tree.root,
        policy=SourcePolicy(max_depth=depth, max_modules=limit),
        client=GitClient(allow_file_transport=True),
    )
    assert ("vendor/dependency/nested/leaf/leaf.py" in {f.path for f in result.files}) == has_leaf
    assert any(d.code == "preparation_limit" for d in result.report.diagnostics) == (not has_leaf)

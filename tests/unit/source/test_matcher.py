"""Native ignore matching retains repository boundaries and stable rule evidence."""

import pytest

from codesense.source.matcher import GitRule, GitRuleMatcher

from .conftest import git


def add(matcher, repo, base, lines, *, priority=20, origin=".gitignore"):
    offset = sum(r.base == base and r.origin == origin for r in matcher.rules.values())
    for line_index, text in enumerate(lines, offset):
        matcher.add(GitRule(len(matcher.rules), repo, base, text, origin, priority, line_index))


def test_whitelist_keeps_non_python_excluded(tmp_path):
    matcher = GitRuleMatcher(tmp_path)
    add(matcher, tmp_path, tmp_path, ("*", "!*/", "!*.py"))
    assert not matcher.check("src/app.py", is_dir=False).ignored
    assert matcher.check("src/Main.java", is_dir=False).ignored


@pytest.mark.parametrize(
    "child_rule,path", [("core.py", "core.py"), ("private/", "private/core.py")]
)
@pytest.mark.parametrize("parent_rule", ["!vendor/", "!vendor/dep/core.py"])
def test_nested_repository_decision_wins(tmp_path, child_rule, path, parent_rule):
    child = tmp_path / "vendor/dep"
    matcher = GitRuleMatcher(tmp_path)
    add(matcher, tmp_path, tmp_path, (parent_rule,))
    add(matcher, child, child, (child_rule,), priority=10, origin="info/exclude")
    assert matcher.check(f"vendor/dep/{path}", is_dir=False).ignored
    add(matcher, child, child, (f"!{child_rule}",))
    assert not matcher.check(f"vendor/dep/{path}", is_dir=False).ignored


def test_loading_order_does_not_change_repository_precedence(tmp_path):
    child = tmp_path / "vendor/dep"
    for reverse in (False, True):
        matcher = GitRuleMatcher(tmp_path)
        entries = [(tmp_path, "!vendor/", 20), (child, "private/", 10)]
        for repo, text, priority in reversed(entries) if reverse else entries:
            add(matcher, repo, repo, (text,), priority=priority)
        assert matcher.check("vendor/dep/private/core.py", is_dir=False).ignored


def test_ordinary_nested_ignore_is_same_repository(tmp_path):
    matcher = GitRuleMatcher(tmp_path)
    add(matcher, tmp_path, tmp_path, ("*.py",))
    add(matcher, tmp_path, tmp_path / "pkg", ("!keep.py",))
    assert not matcher.check("pkg/keep.py", is_dir=False).ignored
    assert matcher.check("pkg/other.py", is_dir=False).ignored


def test_batch_rule_loading_sorts_once(tmp_path):
    class CountedRules(list):
        sorts = 0

        def sort(self, *args, **kwargs):
            self.sorts += 1
            return super().sort(*args, **kwargs)

    matcher = GitRuleMatcher(tmp_path)
    rules = CountedRules()
    matcher._domains[tmp_path] = rules
    add(matcher, tmp_path, tmp_path, tuple(f"file{i}.py" for i in range(100)))
    assert matcher.check("file99.py", is_dir=False).ignored
    assert rules.sorts <= 1


def test_rule_does_not_match_its_own_base(tmp_path):
    matcher = GitRuleMatcher(tmp_path)
    add(matcher, tmp_path, tmp_path, ("*",))
    assert matcher.check("", is_dir=True) is None
    assert matcher.check("core.py", is_dir=False).ignored


def test_double_star_needs_no_regex_marker(tmp_path):
    matcher = GitRuleMatcher(tmp_path)
    add(matcher, tmp_path, tmp_path, ("vendor/**",))
    assert matcher.check("vendor/dep", is_dir=True).ignored
    assert matcher.check("vendor/dep/core.py", is_dir=False).ignored


def test_suppressed_spec_reuses_view_and_preserves_rule_ids(tmp_path, monkeypatch):
    import codesense.source.matcher as module

    original = module.GitIgnoreSpec
    builds = []

    def spec(patterns):
        builds.append(1)
        return original(patterns)

    monkeypatch.setattr(module, "GitIgnoreSpec", spec)
    matcher = GitRuleMatcher(tmp_path)
    add(matcher, tmp_path, tmp_path, ("*", "core.py", "other.py"))
    suppressed = frozenset((0,))
    assert matcher.check("core.py", is_dir=False, suppressed=suppressed).rule_id == 1
    assert matcher.check("other.py", is_dir=False, suppressed=suppressed).rule_id == 2
    assert len(builds) == 1
    add(matcher, tmp_path, tmp_path, ("!core.py",))
    assert not matcher.check("core.py", is_dir=False, suppressed=suppressed).ignored
    assert len(builds) == 2


@pytest.mark.parametrize(
    "lines,paths",
    [
        (("*", "!*/", "!*.py"), ("src/app.py", "src/Main.java")),
        (("vendor/*", "!vendor/dep/"), ("vendor/dep/core.py", "vendor/other/core.py")),
        (
            ("/root.py", r"\!literal.py", r"\#hash.py"),
            ("root.py", "pkg/root.py", "!literal.py", "#hash.py"),
        ),
    ],
)
def test_same_repository_matches_git_check_ignore(tmp_path, lines, paths):
    git(tmp_path, "init")
    (tmp_path / ".gitignore").write_text("\n".join(lines) + "\n")
    matcher = GitRuleMatcher(tmp_path)
    add(matcher, tmp_path, tmp_path, lines)
    import subprocess

    for path in paths:
        result = subprocess.run(
            ["git", "-C", str(tmp_path), "check-ignore", "--no-index", "-q", path],
            capture_output=True,
        )
        assert result.returncode in (0, 1), result.stderr
        match = matcher.check(path, is_dir=False)
        assert bool(match and match.ignored) == (result.returncode == 0)

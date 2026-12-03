"""Range decisions distinguish selected directories from narrow traversal corridors."""

import pytest

from codesense.source.models import SourcePolicy, SourceRules, SourceSpec
from codesense.source.scope import SourceScope


def scope(tmp_path, policy=None):
    return SourceScope(
        tmp_path,
        (
            SourceSpec("python", ("*.py",), SourceRules()),
            SourceSpec("java", ("*.java",), SourceRules()),
        ),
        policy or SourcePolicy(),
    )


def test_shared_defaults_cannot_be_bypassed_by_java(tmp_path):
    selected = scope(tmp_path)
    for directory in ("vendor", ".venv", "node_modules", "build", "tests"):
        assert not selected.should_descend(directory)
        for language in ("python", "java"):
            assert not selected.decide(
                f"{directory}/a.py", is_dir=False, language=language
            ).included


def test_negation_reopens_vendor_without_unlocking_inner_defaults(tmp_path):
    selected = scope(tmp_path)
    selected.add_ignore("", ("!vendor/",), origin=".gitignore")
    assert selected.decide("vendor/a.py", is_dir=False, language="python").included
    for directory in (".venv", "build", "tests"):
        assert not selected.decide(
            f"vendor/{directory}/a.py", is_dir=False, language="python"
        ).included


def test_targeted_negation_creates_only_a_corridor(tmp_path):
    selected = scope(tmp_path)
    selected.add_ignore("", ("vendor/*", "!vendor/infogami/"), origin=".gitignore")
    decision = selected.decide_project("vendor", is_dir=True)
    assert (decision.included, decision.traverse) == (False, True)
    assert selected.decide_project("vendor/infogami", is_dir=True).included
    assert not selected.decide_project("vendor/other", is_dir=True).included
    assert not selected.decide("vendor/other.py", is_dir=False, language="python").included
    selected.add_ignore("", ("vendor/", "!vendor/infogami/"), origin="explicit")
    assert not selected.should_descend("vendor")


def test_leaf_negation_does_not_open_blacklisted_directories(tmp_path):
    selected = scope(tmp_path)
    selected.add_ignore("", ("!*.py",), origin=".gitignore")
    for directory in ("vendor", ".venv", "node_modules"):
        assert not selected.should_descend(directory)


@pytest.mark.parametrize("pattern", ["!**/*.py", "!*/core.py"])
def test_unanchored_glob_negation_does_not_create_global_corridors(tmp_path, pattern):
    selected = scope(tmp_path)
    selected.add_ignore("", (pattern,), origin=".gitignore")
    assert not selected.should_descend("vendor")


def test_directory_include_preserves_nested_defaults(tmp_path):
    selected = scope(tmp_path, SourcePolicy(include=("vendor/infogami/",)))
    assert selected.should_descend("vendor")
    assert selected.decide("vendor/infogami/core.py", is_dir=False, language="python").included
    assert not selected.decide(
        "vendor/infogami/tests/a.py", is_dir=False, language="python"
    ).included
    selected = scope(tmp_path, SourcePolicy(include=("vendor/infogami/tests/",)))
    assert selected.decide("vendor/infogami/tests/a.py", is_dir=False, language="python").included


def test_hard_boundary_and_exclude_win(tmp_path):
    selected = scope(tmp_path, SourcePolicy(include=("**",), exclude=("secret/",)))
    for path in (".git/config", ".codesense/a.py", "secret/a.py", "../outside.py"):
        assert not selected.decide(path, is_dir=False, language="python").included


def test_nested_rules_anchored_and_escaped_patterns(tmp_path):
    selected = scope(tmp_path)
    selected.add_ignore(
        "", ("/root.py", "#comment", "\\!literal.py", "\\#hash.py"), origin=".gitignore"
    )
    assert not selected.decide("root.py", is_dir=False, language="python").included
    assert selected.decide("pkg/root.py", is_dir=False, language="python").included
    assert not selected.decide("!literal.py", is_dir=False, language="python").included
    assert not selected.decide("#hash.py", is_dir=False, language="python").included
    selected.add_ignore("pkg", ("*.py", "!keep.py"), origin="pkg/.gitignore")
    assert not selected.decide("pkg/hidden.py", is_dir=False, language="python").included
    assert selected.decide("pkg/keep.py", is_dir=False, language="python").included


@pytest.mark.parametrize(
    "values",
    [
        {"prepare_timeout": 0},
        {"git_timeout": float("nan")},
        {"git_timeout": float("inf")},
        {"max_depth": 0},
        {"max_modules": -1},
        {"retries": -1},
        {"submodules": "invalid"},
    ],
)
def test_policy_rejects_invalid_values(values):
    with pytest.raises(ValueError):
        SourcePolicy(**values)


def test_generic_leaf_negation_cannot_land_in_someone_elses_corridor(tmp_path):
    selected = scope(tmp_path)
    selected.add_ignore("", ("vendor/*", "!vendor/selected/", "!*.py"), origin=".gitignore")
    assert selected.should_descend("vendor")
    assert selected.decide("vendor/selected/core.py", is_dir=False, language="python").included
    assert not selected.decide("vendor/neighbor.py", is_dir=False, language="python").included


def test_resolved_symlinks_cannot_alias_hard_excluded_content(tmp_path):
    selected = scope(tmp_path)
    for directory in (".codesense", ".git"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "hidden.py").write_text("source")
        alias = tmp_path / f"alias-{directory[1:]}.py"
        alias.symlink_to(tmp_path / directory / "hidden.py")
        assert not selected.decide(alias.name, is_dir=False, language="python").included


def test_git_rule_priority_is_independent_of_loading_order(tmp_path):
    selected = scope(tmp_path)
    selected.add_ignore("", ("!vendor/",), origin=".gitignore")
    selected.add_ignore("vendor/dep", ("!core.py",), origin="vendor/dep/.gitignore")
    selected.add_ignore("vendor/dep", ("core.py",), origin="git-info-exclude", priority=10)
    assert selected.decide("vendor/dep/core.py", is_dir=False, language="python").included


@pytest.mark.parametrize("pattern", ["*", "vendor/*", "vendor/**"])
def test_directory_include_removes_actual_blockers(tmp_path, pattern):
    selected = scope(tmp_path, SourcePolicy(include=("vendor/infogami/",)))
    selected.add_ignore("", (pattern,), origin=".gitignore")
    assert selected.decide("vendor/infogami/core.py", is_dir=False, language="python").included
    assert not selected.decide("vendor/other/core.py", is_dir=False, language="python").included


def test_include_peels_stacked_blockers(tmp_path):
    selected = scope(tmp_path, SourcePolicy(include=("vendor/infogami/",)))
    selected.add_ignore("", ("*", "vendor/**"), origin=".gitignore")
    assert selected.decide("vendor/infogami/core.py", is_dir=False, language="python").included


def test_include_preserves_existing_file_whitelist(tmp_path):
    selected = scope(tmp_path, SourcePolicy(include=("vendor/infogami/",)))
    selected.add_ignore("", ("*", "!*/", "!*.py"), origin=".gitignore")
    assert selected.decide("vendor/infogami/core.py", is_dir=False, language="python").included
    assert not selected.decide("vendor/infogami/Core.java", is_dir=False, language="java").included


def test_include_keeps_descendant_rules_and_defaults(tmp_path):
    selected = scope(tmp_path, SourcePolicy(include=("vendor/infogami/",)))
    selected.add_ignore("", ("*", "*.secret.py"), origin=".gitignore")
    selected.add_ignore("vendor/infogami", ("secrets.py",), origin="child/.gitignore")
    for path in ("secrets.py", "foo.secret.py", "tests/core.py", ".venv/core.py", "build/core.py"):
        assert not selected.decide(
            f"vendor/infogami/{path}", is_dir=False, language="python"
        ).included
    assert selected.decide("vendor/infogami/core.py", is_dir=False, language="python").included


def test_reopened_rule_is_confined_to_include_target(tmp_path):
    selected = scope(tmp_path, SourcePolicy(include=("vendor/infogami/",)))
    selected.add_ignore("", ("*", "!*.py", "vendor/**"), origin=".gitignore")
    assert not selected.decide("vendor/neighbor.py", is_dir=False, language="python").included
    assert not selected.decide("vendor/other/core.py", is_dir=False, language="python").included


@pytest.mark.parametrize(
    "negation,path",
    [("!vendor/leak.py", "vendor/leak.py"), ("!vendor/other/", "vendor/other/core.py")],
)
def test_cli_corridor_does_not_resurrect_git_leaf_exception(tmp_path, negation, path):
    selected = scope(tmp_path, SourcePolicy(include=("vendor/dep/",)))
    selected.add_ignore("", ("*", negation), origin=".gitignore")
    assert selected.decide("vendor/dep/core.py", is_dir=False, language="python").included
    assert not selected.decide(path, is_dir=False, language="python").included


def test_include_of_allowed_directory_does_not_erase_child_only_rule(tmp_path):
    selected = scope(tmp_path, SourcePolicy(include=("vendor/",)))
    selected.add_ignore("", ("vendor/*",), origin=".gitignore")
    assert not selected.decide("vendor/core.py", is_dir=False, language="python").included


def test_file_include_does_not_select_siblings(tmp_path):
    selected = scope(tmp_path, SourcePolicy(include=("vendor/dep/core.py",)))
    selected.add_ignore("", ("vendor/",), origin=".gitignore")
    assert selected.decide("vendor/dep/core.py", is_dir=False, language="python").included
    assert not selected.decide("vendor/dep/other.py", is_dir=False, language="python").included


def test_logical_exclusion_invalidates_cached_decision(tmp_path):
    selected = scope(tmp_path, SourcePolicy(include=("dep/",)))
    assert selected.decide_project("dep/core.py", is_dir=False).included
    assert selected.exclude_subtrees(("dep",), reason="submodule_ignore", origin="policy") == ()
    result = selected.decide_project("dep/core.py", is_dir=False)
    assert not result.included
    assert result.reason == "submodule_ignore"
    assert selected.decide_project("dependency/core.py", is_dir=False).included


def test_invalid_exclusion_does_not_discard_valid_entries(tmp_path):
    selected = scope(tmp_path)
    notes = selected.exclude_subtrees(
        (".", "", "../out", "dep"), reason="submodule_ignore", origin="policy"
    )
    assert len(notes) == 3
    assert all(note.code == "invalid_submodule_path" for note in notes)
    assert selected.decide_project("main.py", is_dir=False).included
    assert not selected.decide_project("dep/core.py", is_dir=False).included


def test_logical_alias_exclusion_does_not_exclude_other_name(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "alias").symlink_to(tmp_path / "real", target_is_directory=True)
    selected = scope(tmp_path)
    selected.exclude_subtrees(("alias",), reason="submodule_ignore", origin="policy")
    assert not selected.decide_project("alias/core.py", is_dir=False).included
    assert selected.decide_project("real/core.py", is_dir=False).included


def test_traversal_decision_preserves_project_corridor(tmp_path):
    selected = scope(tmp_path)
    selected.add_ignore("", ("vendor/*", "!vendor/infogami/"), origin=".gitignore")
    decision = selected.traversal_decision("vendor")
    assert (decision.included, decision.traverse) == (False, True)


def test_traversal_decision_accepts_any_active_language(tmp_path):
    selected = SourceScope(
        tmp_path,
        (
            SourceSpec("java", ("*.java",), SourceRules(directories=("example",))),
            SourceSpec("python", ("*.py",), SourceRules()),
        ),
        SourcePolicy(),
    )
    decision = selected.traversal_decision("example")
    assert (decision.included, decision.traverse) == (True, True)


def test_all_languages_reject_reports_language_filter(tmp_path):
    selected = SourceScope(
        tmp_path,
        (SourceSpec("java", ("*.java",), SourceRules(directories=("example",))),),
        SourcePolicy(),
    )
    decision = selected.traversal_decision("example")
    assert not decision.traverse
    assert decision.reason == "language_filter"
    assert "java" in decision.origin

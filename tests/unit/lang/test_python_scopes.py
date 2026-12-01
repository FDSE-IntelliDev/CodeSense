"""Lexical lookup with file-local facts and no parser dependency."""

from codesense.lang.base import BindingFact, ScopeFact, SourceSpan
from codesense.lang.python.scopes import PythonScopes


def _span(line):
    return SourceSpan(line, 0, line, 5)


def _scope(scope_id, parent_id, kind):
    return ScopeFact(scope_id, parent_id, kind, SourceSpan(1, 0, 100, 0))


def _binding(scope, name, target, line, *, kind="import_symbol", conditional=False):
    return BindingFact(scope, name, kind, target, _span(line), conditional=conditional)


def test_method_and_nested_function_bare_lookup_skip_class():
    scopes = PythonScopes(
        (
            _scope("module", None, "module"),
            _scope("class", "module", "class"),
            _scope("method", "class", "function"),
            _scope("nested", "method", "function"),
            _scope("lambda", "class", "lambda"),
        ),
        (
            _binding("module", "helper", "dependency.helper", 50),
            _binding("class", "helper", "other.helper", 10),
            _binding("method", "local", "", 25, kind="assignment"),
        ),
    )

    for current in ("method", "nested", "lambda"):
        resolved = scopes.lookup("helper", scope_id=current, line=20)
        assert resolved.binding.target == "dependency.helper"
    assert scopes.lookup("local", scope_id="method", line=20).status == "uncertain"
    assert scopes.lookup("helper", scope_id="module", line=20).status == "missing"


def test_class_body_and_method_decorator_keep_definition_environment():
    scopes = PythonScopes(
        (
            _scope("module", None, "module"),
            _scope("outer", "module", "class"),
            _scope("inner", "outer", "class"),
            _scope("method", "inner", "function"),
        ),
        (
            _binding("module", "marked", "dependency.marked", 2),
            _binding("outer", "marked", "outer_dep.marked", 10),
            _binding("inner", "marked", "inner_dep.marked", 20),
            _binding("method", "marked", "", 30, kind="parameter"),
        ),
    )

    assert scopes.lookup("marked", scope_id="inner", line=19).binding.target == "dependency.marked"
    assert scopes.lookup("marked", scope_id="inner", line=29).binding.target == "inner_dep.marked"


def test_global_and_nonlocal_directives_choose_their_binding_owner():
    scopes = PythonScopes(
        (
            _scope("module", None, "module"),
            _scope("outer", "module", "function"),
            _scope("inner", "outer", "function"),
        ),
        (
            _binding("module", "target", "dependency.target", 2),
            _binding("outer", "target", "closure.target", 5),
            _binding("outer", "other", "closure.other", 6),
            _binding("inner", "target", "", 10, kind="global"),
            _binding("inner", "other", "", 11, kind="nonlocal"),
            _binding("inner", "unknown", "", 12, kind="nonlocal"),
            _binding("inner", "target", "", 14, kind="assignment"),
        ),
    )

    assert scopes.lookup("target", scope_id="inner", line=13).binding.target == "dependency.target"
    assert scopes.lookup("target", scope_id="inner", line=15).binding.target == ""
    assert scopes.lookup("other", scope_id="inner", line=13).binding.target == "closure.other"
    assert scopes.lookup("unknown", scope_id="inner", line=13).status == "uncertain"


def test_conditional_bindings_and_deferred_redefinitions_are_uncertain():
    scopes = PythonScopes(
        (_scope("module", None, "module"), _scope("body", "module", "function")),
        (
            _binding("module", "marked", "pkg.marked", 2),
            _binding("module", "marked", "other.marked", 10, conditional=True),
            _binding("module", "latest", "pkg.latest", 3),
            _binding("module", "latest", "other.latest", 11),
            _binding("module", "*", "unknown.*", 12),
        ),
    )

    assert scopes.lookup("marked", scope_id="module", line=11).status == "uncertain"
    assert scopes.lookup("latest", scope_id="body", line=5).status == "uncertain"
    assert scopes.lookup("staticmethod", scope_id="module", line=13).status == "uncertain"


def test_uncertain_lookup_retains_known_repeated_and_conditional_candidates():
    scopes = PythonScopes(
        (_scope("module", None, "module"), _scope("body", "module", "function")),
        (
            _binding("module", "helper", "helper", 2, kind="declaration"),
            _binding("module", "helper", "helper", 4, kind="declaration"),
            _binding("module", "branch", "branch", 6, kind="declaration", conditional=True),
            _binding("module", "*", "unknown.*", 8),
        ),
    )

    repeated = scopes.lookup("helper", scope_id="body", line=3)
    assert repeated.status == "uncertain"
    assert repeated.candidates == ()  # The deferred wildcard can invalidate any candidate.
    conditional = scopes.lookup("branch", scope_id="module", line=7)
    assert conditional.status == "uncertain"
    assert [fact.target for fact in conditional.candidates] == ["branch"]

    without_wildcard = PythonScopes(
        (_scope("module", None, "module"), _scope("body", "module", "function")),
        (
            _binding("module", "helper", "helper", 2, kind="declaration"),
            _binding("module", "helper", "helper", 4, kind="declaration"),
        ),
    )
    repeated = without_wildcard.lookup("helper", scope_id="body", line=3)
    assert repeated.status == "uncertain"
    assert [fact.span.line for fact in repeated.candidates] == [2, 4]

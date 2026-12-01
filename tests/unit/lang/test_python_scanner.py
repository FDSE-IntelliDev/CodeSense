import subprocess
import sys
from types import SimpleNamespace

import pytest

from codesense.lang.base import ParserUnavailableError
from codesense.lang.python.scanner import PythonDeclarationScanner
from tests.unit.lang.python_support import scan_python


@pytest.mark.slow
def test_extracts_class_functions_async_nested_and_attributes():
    result = scan_python(
        "VALUE = 1\n"
        "def outer():\n    def inner(): pass\n"
        "class Service:\n    field: int = 2\n"
        "    async def run(self):\n        def helper(): pass\n        local = 0\n"
        "    def __init__(self): pass\n    def __new__(cls): pass\n"
    )
    assert [(d.qualified_name, d.kind) for d in result.declarations] == [
        ("VALUE", "variable"),
        ("outer", "function"),
        ("outer.inner", "function"),
        ("Service", "class"),
        ("Service.field", "field"),
        ("Service.run", "method"),
        ("Service.run.helper", "function"),
        ("Service.__init__", "method"),
        ("Service.__new__", "method"),
    ]
    assert result.declarations[5].modifiers == frozenset({"async"})


@pytest.mark.slow
def test_signature_and_docstring_belong_to_exact_owner():
    outer, inner = scan_python(
        '@decorator("x")\ndef outer(\n    x: int = default(),\n) -> list[int]:\n'
        '    def inner():\n        """inner docs"""\n'
        "    return x\n"
    ).declarations
    assert outer.signature == "def outer(\n    x: int = default(),\n) -> list[int]:"
    assert outer.doc == ""
    assert inner.doc == "inner docs"
    assert (outer.line, outer.definition_span.line) == (1, 2)
    assert outer.annotations[0].name == "decorator"
    assert outer.annotations[0].args == '"x"'


@pytest.mark.slow
def test_truncated_tail_keeps_ready_function():
    result = scan_python("def ready():\n    return 1\n\ndef unfinished(\n")
    assert [d.name for d in result.declarations] == ["ready"]
    assert result.diagnostics.items


@pytest.mark.slow
def test_missing_colon_keeps_following_valid_function():
    result = scan_python("def broken()\n    return 1\n\ndef ready():\n    return 1\n")
    assert [d.name for d in result.declarations] == ["ready"]
    assert result.diagnostics.items


@pytest.mark.slow
def test_broken_method_does_not_drop_class_siblings():
    result = scan_python(
        "class A:\n def bad(self):\n  answer =\n def good(self):\n  return 1\ndef later(): pass\n"
    )
    assert [(d.qualified_name, d.parse_status) for d in result.declarations] == [
        ("A", "recovered"),
        ("A.bad", "recovered"),
        ("A.good", "complete"),
        ("later", "complete"),
    ]
    assert result.diagnostics.recovered_declarations == 2


@pytest.mark.slow
def test_unicode_columns_use_utf8_bytes():
    result = scan_python("前 = 1; 后 = call()\n")
    assert result.declarations[1].column == 9
    assert next(use for use in result.uses if use.kind == "calls").span.column == 15


@pytest.mark.slow
def test_duplicate_and_property_definitions_keep_distinct_keys():
    result = scan_python(
        "class Service:\n    @property\n    def data(self): pass\n"
        "    @data.setter\n    def data(self, value): pass\n"
    )
    keys = [b.owner for b in result.bindings if b.name == "data" and b.kind == "declaration"]
    assert [key.lexical_name for key in keys] == ["Service.data", "Service.data"]
    assert len(set(keys)) == 2


@pytest.mark.slow
def test_empty_and_error_only_source_return_diagnostics_without_exception():
    assert scan_python("").diagnostics.items == ()
    result = scan_python("def bad(\n")
    assert result.declarations == ()
    assert result.diagnostics.items[0].code == "error"


@pytest.mark.slow
def test_evaluation_scopes_and_import_bindings():
    result = scan_python(
        "import package.child, package.other as alias\n"
        "from ..sub import base as Parent, factory\n"
        "@alias.decorate()\nclass C(Parent):\n"
        "    def method(self, first: Hint = factory(), *args, **kw):\n"
        "        global shared\n        shared = 3\n        local = alias.make()\n"
        "        def nested():\n            nonlocal local\n            return local\n"
        "        return self.run(first)\n"
    )
    imports = {
        (b.name, b.kind, b.target, b.relative_level)
        for b in result.bindings
        if b.kind.startswith("import")
    }
    assert imports == {
        ("package", "import_module", "package", 0),
        ("alias", "import_module", "package.other", 0),
        ("Parent", "import_symbol", "sub.base", 2),
        ("factory", "import_symbol", "sub.factory", 2),
    }
    scopes = {scope.scope_id: scope for scope in result.scopes}
    uses = {(u.kind, u.qualifier, u.name): u for u in result.uses}
    assert uses["calls", "alias", "decorate"].scope_id == "module"
    assert uses["base", "", "Parent"].owner.lexical_name == "C"
    default = uses["calls", "", "factory"]
    assert scopes[default.scope_id].kind == "class"
    assert default.owner.lexical_name == "C.method"
    method = uses["calls", "self", "run"]
    assert scopes[method.scope_id].kind == "function"
    assert method.owner.lexical_name == "C.method"
    assert {b.name for b in result.bindings if b.kind == "parameter"} == {
        "self",
        "first",
        "args",
        "kw",
    }
    assert {(b.kind, b.name) for b in result.bindings} >= {
        ("global", "shared"),
        ("nonlocal", "local"),
        ("assignment", "local"),
    }


def test_parser_is_injected_and_import_is_lazy():
    # Fresh interpreter guards against another test having loaded the dependency.
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import codesense.lang.python.scanner; "
            "assert 'tree_sitter_languages' not in sys.modules",
        ],
        check=True,
    )
    calls = []
    root = SimpleNamespace(type="module", start_point=(0, 0), end_point=(0, 3), children=())

    class Source(str):
        def encode(self, encoding):
            calls.append(encoding)
            return super().encode(encoding)

    def parse(data):
        calls.append(data)
        return SimpleNamespace(root_node=root)

    result = PythonDeclarationScanner(SimpleNamespace(parse=parse)).scan(Source("前"))
    assert calls == ["utf-8", "前".encode()]
    assert result.scopes[0].scope_id == "module"


def test_missing_grammar_raises_parser_unavailable(monkeypatch):
    cause = RuntimeError("grammar could not load")

    def get_parser(language):
        assert language == "python"
        raise cause

    monkeypatch.setitem(
        sys.modules, "tree_sitter_languages", SimpleNamespace(get_parser=get_parser)
    )
    with pytest.raises(ParserUnavailableError, match="grammar could not load") as exc:
        PythonDeclarationScanner.for_python()
    assert exc.value.__cause__ is cause


@pytest.mark.slow
def test_damaged_call_does_not_emit_uses_or_drop_sibling_call():
    result = scan_python("def f():\n    bad(1 2)\n    good()\n")
    assert result.declarations[0].parse_status == "recovered"
    assert [call.name for call in result.declarations[0].calls] == ["good"]
    assert [use.name for use in result.uses] == ["good"]
    assert [item.code for item in result.diagnostics.items] == ["error"]


@pytest.mark.slow
def test_nested_header_and_lambda_body_keep_lexical_scope_and_call_owner():
    result = scan_python(
        "def outer():\n"
        "    @decorate()\n"
        "    def nested(arg=default()):\n"
        "        inner(arg)\n"
        "    thunk = lambda arg=seed(): body(arg)\n"
        "    outer_body()\n"
    )
    outer, nested = result.declarations
    assert [call.name for call in outer.calls] == ["seed", "outer_body"]
    assert [call.name for call in nested.calls] == ["inner"]
    uses = {use.name: use for use in result.uses if use.kind == "calls"}
    assert uses["decorate"].scope_id == uses["default"].scope_id == "outer@1:0"
    assert uses["decorate"].owner.lexical_name == "outer.nested"
    assert uses["seed"].scope_id == "outer@1:0"
    assert uses["body"].scope_id == "outer.<lambda>@5:12"
    assert uses["body"].owner.lexical_name == "outer"


@pytest.mark.slow
def test_import_bindings_keep_loaded_module_separate_from_bound_value():
    result = scan_python(
        "import pkg.sub, pkg.other as mod\n"
        "from .subpackage import action as execute\n"
        "from . import local\n"
    )
    assert [
        (binding.name, binding.target, binding.imported_module, binding.relative_level)
        for binding in result.bindings
    ] == [
        ("pkg", "pkg", "pkg.sub", 0),
        ("mod", "pkg.other", "pkg.other", 0),
        ("execute", "subpackage.action", "subpackage", 1),
        ("local", "local", "", 1),
    ]


@pytest.mark.slow
def test_control_flow_marks_conditional_bindings_in_their_own_scope():
    result = scan_python(
        "import always\n"
        "if condition:\n"
        "    from helpers import decorator\n"
        "    def nested(arg):\n        import inside\n"
        "for item in items:\n    value = item\n"
        "try:\n    import fragile\nexcept ImportError:\n    import fallback\n"
        "match item:\n    case 1:\n        import only_one\n"
    )
    flags = {binding.name: binding.conditional for binding in result.bindings}
    assert flags == {
        "always": False,
        "decorator": True,
        "nested": True,
        "arg": False,
        "inside": False,
        "item": True,
        "value": True,
        "fragile": True,
        "fallback": True,
        "only_one": True,
    }


@pytest.mark.slow
def test_dotted_imports_normalize_tokens_and_retain_source_positions():
    result = scan_python(
        "import pkg . sub\nfrom pkg . sub import deco\nfrom . . pkg . core import func as run\n"
    )
    assert [
        (b.name, b.target, b.imported_module, b.relative_level, b.span.line, b.span.column)
        for b in result.bindings
    ] == [
        ("pkg", "pkg", "pkg.sub", 0, 1, 7),
        ("deco", "pkg.sub.deco", "pkg.sub", 0, 2, 22),
        ("run", "pkg.core.func", "pkg.core", 2, 3, 35),
    ]


@pytest.mark.slow
@pytest.mark.parametrize(
    "statement, kind", [("del staticmethod", "deletion"), ("staticmethod = bad(1 2)", "assignment")]
)
def test_deletion_and_broken_assignment_target_preserve_local_shadow(statement, kind):
    result = scan_python(
        "MODULE = bad(1 2)\n"
        "def outer():\n"
        "    @staticmethod\n"
        "    def nested(): pass\n"
        f"    {statement}\n"
    )
    assert [d.name for d in result.declarations] == ["outer", "nested"]
    assert [
        (b.name, b.scope_id, b.kind, b.target) for b in result.bindings if b.name == "staticmethod"
    ] == [("staticmethod", "outer@2:0", kind, "")]
    assert [u.name for u in result.uses] == ["staticmethod"]


@pytest.mark.slow
def test_parenthesized_targets_and_complex_base_source_text():
    result = scan_python(
        "class Child((Base), factory(), Generic[Arg], metaclass=Meta): pass\n"
        "def f():\n    (factory)()\n    (obj.method)()\n"
    )
    child, function = result.declarations
    assert child.supertypes == ("(Base)", "factory()", "Generic[Arg]")
    assert [u.name for u in result.uses if u.kind == "base"] == ["Base", "Generic"]
    assert [(c.receiver, c.name) for c in function.calls] == [("", "factory"), ("obj", "method")]
    assert any(u.name == "Meta" and u.kind == "references" for u in result.uses)


@pytest.mark.slow
def test_damaged_compound_expression_is_a_local_relation_boundary():
    result = scan_python("def f():\n    good() + @ broken()\n    later()\n")
    assert [u.name for u in result.uses] == ["later"]
    assert [item.code for item in result.diagnostics.items] == ["error"]


@pytest.mark.slow
def test_mixed_store_visits_receiver_and_index_without_reading_target_names():
    result = scan_python(
        "def f():\n"
        "    (x, get_obj().field, get_map()[index()]) = rhs()\n"
        "    del x, get_obj().field, get_map()[index()]\n"
    )
    assert [(b.kind, b.name) for b in result.bindings if b.kind in {"assignment", "deletion"}] == [
        ("assignment", "x"),
        ("deletion", "x"),
    ]
    assert {u.name for u in result.uses} == {"get_obj", "get_map", "index", "rhs"}
    assert len(result.declarations[0].calls) == 7


@pytest.mark.slow
def test_parameter_bindings_retain_positional_and_keyword_slot_kinds():
    result = scan_python(
        "class C:\n"
        "    def run(self: C, a=1, /, b: int=2, *args: str, c, d: int=3, **opts: str): pass\n"
        "    def stars(*self): pass\n"
        "    def bare(*, self: C): pass\n"
        "    def attrs(**self): pass\n"
        "f = lambda a, /, b=2, *args, c=3, **opts: None\n"
        "g = lambda *, value: None\n"
    )
    by_scope = {}
    for binding in result.bindings:
        if binding.kind == "parameter":
            by_scope.setdefault(binding.scope_id.split("@")[0], []).append(
                (binding.name, binding.parameter_kind)
            )
    assert by_scope == {
        "C.run": [
            ("self", "positional"),
            ("a", "positional"),
            ("b", "positional"),
            ("args", "vararg"),
            ("c", "keyword_only"),
            ("d", "keyword_only"),
            ("opts", "kwarg"),
        ],
        "C.stars": [("self", "vararg")],
        "C.bare": [("self", "keyword_only")],
        "C.attrs": [("self", "kwarg")],
        "<lambda>": [
            ("a", "positional"),
            ("b", "positional"),
            ("args", "vararg"),
            ("c", "keyword_only"),
            ("opts", "kwarg"),
            ("value", "keyword_only"),
        ],
    }

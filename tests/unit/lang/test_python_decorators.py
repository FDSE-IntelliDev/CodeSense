"""Stage 1 decorator normalization through the real Python grammar."""

from textwrap import dedent

import pytest

from codesense.lang.python import PythonLanguage
from codesense.lang.python.scopes import PythonScopes
from codesense.text.split import split_identifier

pytestmark = pytest.mark.slow


def test_decorator_arguments_are_tokens_not_executed(tmp_path):
    path = tmp_path / "should-not-exist"
    language = PythonLanguage()
    source = f"""
        @router.someRoute("用户", op=__import__("pathlib").Path({str(path)!r}).touch())
        def handle():
            pass
    """
    (declaration,) = language.scan(dedent(source)).declarations
    (use,) = declaration.annotations

    assert use.name == "router.someRoute"
    assert use.target_name == "handle"
    assert use.target_kind == "function"
    assert "touch()" in use.args
    assert not path.exists()
    terms = language.annotation_terms(declaration, split_identifier)
    assert ("@router.someRoute", "annotation") in terms
    assert ("route", "annotation") in terms
    assert ("用户", "annotation_arg") in terms
    assert ("touch", "annotation_arg") in terms
    assert all(call.name != "touch" for call in declaration.calls)


def test_type_hints_are_not_decorator_postings():
    language = PythonLanguage()
    (declaration,) = language.scan("def handle(value: Request) -> Response: pass").declarations
    assert language.annotation_terms(declaration, split_identifier) == []


def test_shadowed_staticmethod_is_not_a_modifier():
    source = """
        def staticmethod(fn): return fn
        class API:
            @staticmethod
            def handle(): pass
    """
    handle = PythonLanguage().scan(dedent(source)).declarations[-1]
    assert handle.annotations[0].name == "staticmethod"
    assert handle.annotations[0].canonical_name == ""
    assert handle.modifiers == frozenset()


def test_builtin_decorators_keep_raw_names_and_modifiers():
    source = """
        from abc import abstractmethod as required
        class API:
            @staticmethod
            async def build(): pass

            @classmethod
            def make(cls): pass

            @property
            @required
            def value(self): pass
    """
    _, build, make, value = PythonLanguage().scan(dedent(source)).declarations
    assert build.modifiers == {"async", "staticmethod"}
    assert make.modifiers == {"classmethod"}
    assert value.modifiers == {"property", "abstractmethod"}
    assert tuple(use.name for use in value.annotations) == ("property", "required")
    assert value.annotations[1].canonical_name == "abc.abstractmethod"


def test_stage_one_finalizes_canonical_name_before_postings():
    source = """
        import example.routing as api
        class Handler:
            @staticmethod
            @api.route('/first')
            def first(staticmethod): pass

            staticmethod = custom
            api = custom

            @staticmethod
            @api.route('/second')
            def second(): pass

        @later.route()
        def before_import(): pass

        import example as later
    """
    language = PythonLanguage()
    scan = language.scan_file(dedent(source), path="pkg/api.py")
    declarations = {declaration.name: declaration for declaration in scan.declarations}
    first, second, before = (declarations[name] for name in ("first", "second", "before_import"))
    assert first.modifiers == {"staticmethod"}
    assert ("@example.routing.route", "annotation") in language.annotation_terms(
        first, split_identifier
    )
    assert second.modifiers == frozenset()
    assert all(use.canonical_name == "" for use in (*second.annotations, *before.annotations))


def test_conditional_and_unbound_local_decorators_do_not_prove_builtin():
    source = """
        if enabled:
            from builtins import staticmethod
        @staticmethod
        def conditional(): pass

        def outer():
            @classmethod
            def unbound(): pass
            del classmethod

            @property
            def broken(): pass
            property = bad(1 2)
    """
    declarations = {
        declaration.name: declaration
        for declaration in PythonLanguage().scan(dedent(source)).declarations
    }
    for name in ("conditional", "unbound", "broken"):
        assert declarations[name].modifiers == frozenset()
        assert declarations[name].annotations[0].canonical_name == ""


def test_class_assignment_rhs_uses_previous_completed_binding():
    source = """
        class API:
            def make(): pass
            make = make()
    """
    scan = PythonLanguage().scan(dedent(source))
    call = next(use for use in scan.uses if use.kind == "calls")
    scopes = PythonScopes(scan.scopes, scan.bindings, scan.declarations)
    resolved = scopes.lookup(
        "make", scope_id=call.scope_id, line=call.span.line, column=call.span.column
    )
    assert resolved.binding.kind == "declaration"
    assert resolved.binding.owner.definition_line == 3


def test_nested_decorator_does_not_assume_later_module_import_is_ready():
    source = """
        def outer():
            @marked
            def nested(): pass

        from abc import abstractmethod as marked
    """
    nested = PythonLanguage().scan(dedent(source)).declarations[1]
    assert nested.annotations[0].canonical_name == ""
    assert nested.modifiers == frozenset()


def test_deleted_module_and_class_imports_do_not_prove_decorator_identity():
    source = """
        from abc import abstractmethod as marked
        del marked

        @marked
        def plain(): pass

        class API:
            from abc import abstractmethod as marked
            del marked

            @marked
            def handle(self): pass
    """
    declarations = {d.name: d for d in PythonLanguage().scan(dedent(source)).declarations}
    for name in ("plain", "handle"):
        assert declarations[name].annotations[0].canonical_name == ""
        assert declarations[name].modifiers == frozenset()


def test_body_lookup_allows_unique_later_module_declaration():
    source = """
        def run():
            helper()
        def helper(): pass
    """
    scan = PythonLanguage().scan(dedent(source))
    scopes = PythonScopes(scan.scopes, scan.bindings, scan.declarations)
    call = next(use for use in scan.uses if use.kind == "calls")
    resolved = scopes.lookup(
        call.name, scope_id=call.scope_id, line=call.span.line, column=call.span.column
    )
    assert resolved.binding.owner.lexical_name == "helper"


def test_damaged_local_statement_only_taints_its_own_decorator_environment():
    source = """
        class API:
            def outer(self):
                @property
                def nested(): pass
                property = +

            @staticmethod
            def handle(): pass
    """
    declarations = {d.name: d for d in PythonLanguage().scan(dedent(source)).declarations}
    assert declarations["nested"].modifiers == frozenset()
    assert declarations["nested"].annotations[0].canonical_name == ""
    assert declarations["handle"].modifiers == {"staticmethod"}


def test_later_module_error_does_not_taint_earlier_eager_decorator():
    source = """
        @property
        def earlier(): pass

        property = +
    """
    earlier = PythonLanguage().scan(dedent(source)).declarations[0]
    assert earlier.modifiers == {"property"}


def test_class_global_decorator_does_not_assume_builtin_before_deferred_rebind():
    source = """
        def outer():
            class API:
                global staticmethod
                @staticmethod
                def handle(): pass

        staticmethod = custom
    """
    handle = PythonLanguage().scan(dedent(source)).declarations[2]
    assert handle.modifiers == frozenset()
    assert handle.annotations[0].canonical_name == ""


def test_forwarded_nonlocal_write_blocks_decorator_certainty():
    source = """
        def outer():
            from abc import abstractmethod as marked
            def middle():
                nonlocal marked
                marked = custom
                def inner():
                    nonlocal marked
                    @marked
                    def nested(): pass
    """
    nested = PythonLanguage().scan(dedent(source)).declarations[-1]
    assert nested.modifiers == frozenset()
    assert nested.annotations[0].canonical_name == ""


@pytest.mark.parametrize(
    "outer, directive, indent",
    [("", "global", ""), ("def outer():\n", "nonlocal", "    ")],
)
def test_eager_class_directive_writes_are_visible_to_later_sibling_classes(
    outer, directive, indent
):
    body = f"""
        from abc import abstractmethod as deco
        class Config:
            {directive} deco
            deco = object()
        class View:
            @deco
            def run(self): pass
    """
    source = outer + "".join(f"{indent}{line}\n" for line in dedent(body).splitlines())
    run = PythonLanguage().scan(source).declarations[-1]
    assert run.annotations[0].canonical_name == ""
    assert run.modifiers == frozenset()


def test_unconditional_class_directive_import_updates_module_identity():
    source = """
        deco = unknown
        class Config:
            global deco
            from abc import abstractmethod as deco
        @deco
        def run(): pass
    """
    run = PythonLanguage().scan(dedent(source)).declarations[-1]
    assert run.annotations[0].canonical_name == "abc.abstractmethod"
    assert run.modifiers == {"abstractmethod"}


def test_conditional_and_deferred_class_directive_writes_remain_uncertain():
    source = """
        from abc import abstractmethod as branch
        from abc import abstractmethod as deferred
        if enabled:
            class Config:
                class Inner:
                    global branch
                    from other import mark as branch
        @branch
        def after_branch(): pass
        def late():
            class Other:
                global deferred
                from other import mark as deferred
        @deferred
        def after_deferred(): pass
    """
    declarations = {d.name: d for d in PythonLanguage().scan(dedent(source)).declarations}
    for name in ("after_branch", "after_deferred"):
        assert declarations[name].annotations[0].canonical_name == ""
        assert declarations[name].modifiers == frozenset()


def test_completed_deletions_restore_class_and_module_fallback():
    source = """
        from custom import staticmethod
        del staticmethod
        @staticmethod
        def module(): pass

        from abc import abstractmethod as deco
        class API:
            from custom import staticmethod, deco
            del staticmethod, deco

            @staticmethod
            @deco
            def handle(): pass
    """
    declarations = {d.name: d for d in PythonLanguage().scan(dedent(source)).declarations}
    assert declarations["module"].modifiers == {"staticmethod"}
    assert declarations["handle"].modifiers == {"staticmethod", "abstractmethod"}
    assert declarations["handle"].annotations[1].canonical_name == "abc.abstractmethod"


def test_conditional_and_callable_deletions_keep_builtin_uncertain():
    source = """
        class API:
            from custom import staticmethod
            if enabled:
                del staticmethod
            @staticmethod
            def conditional(): pass
        def outer():
            from custom import staticmethod
            del staticmethod
            @staticmethod
            def local(): pass
    """
    declarations = {d.name: d for d in PythonLanguage().scan(dedent(source)).declarations}
    for name in ("conditional", "local"):
        assert declarations[name].annotations[0].canonical_name == ""
        assert declarations[name].modifiers == frozenset()

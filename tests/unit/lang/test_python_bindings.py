"""Project binding resolution over synthetic scan facts."""

from dataclasses import replace

import pytest

from codesense.lang.base import (
    BindingFact,
    Declaration,
    DeclarationKey,
    IndexedDeclaration,
    IndexedSource,
    RelationContext,
    ScanResult,
    ScopeFact,
    SourceSpan,
    UseFact,
)
from codesense.lang.python.bindings import PythonBindings
from tests.unit.lang.python_support import scan_python


@pytest.mark.slow
def test_captured_unknown_local_never_resolves_to_its_function_owner():
    from tests.unit.lang.test_python_relations import context_for

    ctx = context_for({"main.py": "def outer(value):\n cb = value\n def inner(): return cb()\n"})
    use = next(u for u in ctx.files[0].scan.uses if u.kind == "calls")
    result = PythonBindings(ctx).resolve_use("main.py", use)
    assert result.status == "unresolved" and result.symbol_ids == ()


@pytest.mark.slow
@pytest.mark.parametrize(
    "expression",
    [
        "[handler() for handler in items]",
        "{handler() for handler in items}",
        "{handler: handler() for handler in items}",
        "(handler() for handler in items)",
    ],
)
def test_comprehension_target_shadows_imported_callable(expression):
    from tests.unit.lang.test_python_relations import context_for

    ctx = context_for(
        {
            "lib.py": "def handler(): pass\n",
            "main.py": f"from lib import handler\ndef run(items): return {expression}\n",
        }
    )
    source = next(f for f in ctx.files if f.file == "main.py")
    use = next(u for u in source.scan.uses if u.kind == "calls" and u.name == "handler")
    result = PythonBindings(ctx).resolve_use("main.py", use)
    assert result.status == "unresolved" and not result.symbol_ids


@pytest.mark.slow
def test_first_comprehension_iterable_uses_enclosing_binding():
    from tests.unit.lang.test_python_relations import context_for

    ctx = context_for(
        {
            "lib.py": "def handler(): pass\n",
            "main.py": (
                "from lib import handler\ndef run(): return [handler for handler in handler()]\n"
            ),
        }
    )
    source = next(f for f in ctx.files if f.file == "main.py")
    use = next(u for u in source.scan.uses if u.kind == "calls")
    result = PythonBindings(ctx).resolve_use("main.py", use)
    assert result.status == "resolved"
    assert result.symbol_ids == (ctx.files[0].declarations[0].symbol_id,)


@pytest.mark.slow
@pytest.mark.parametrize(
    "expression,expected",
    [("[helper() for _ in (1,)]", "unresolved"), ("(helper() for _ in (1,))", "resolved")],
)
def test_eager_and_lazy_comprehension_ancestor_timing(expression, expected):
    from tests.unit.lang.test_python_relations import context_for

    ctx = context_for({"main.py": f"class C:\n values = {expression}\ndef helper(): pass\n"})
    use = next(u for u in ctx.files[0].scan.uses if u.kind == "calls")
    assert PythonBindings(ctx).resolve_use("main.py", use).status == expected


@pytest.mark.slow
def test_comprehension_walrus_reserves_the_enclosing_function_local():
    from tests.unit.lang.test_python_relations import context_for

    ctx = context_for(
        {
            "lib.py": "def handler(): pass\n",
            "main.py": "from lib import handler\ndef run(items):\n"
            " values = [(handler := value) for value in items]\n return handler()\n",
        }
    )
    source = next(f for f in ctx.files if f.file == "main.py")
    use = next(u for u in source.scan.uses if u.kind == "calls")
    assert PythonBindings(ctx).resolve_use("main.py", use).status == "unresolved"


@pytest.mark.slow
@pytest.mark.parametrize(
    "statement,expression", [("from lib import run", "run()"), ("import lib", "lib.run()")]
)
def test_class_global_write_invalidates_external_exports(statement, expression):
    from tests.unit.lang.test_python_relations import context_for

    ctx = context_for(
        {
            "lib.py": "def run(): pass\nclass C:\n global run\n run = 42\n",
            "main.py": f"{statement}\ndef caller(): return {expression}\n",
        }
    )
    source = next(f for f in ctx.files if f.file == "main.py")
    use = next(u for u in source.scan.uses if u.kind == "calls")
    assert PythonBindings(ctx).resolve_use("main.py", use).status != "resolved"


@pytest.mark.slow
def test_missing_export_in_one_module_root_retains_ambiguity():
    from tests.unit.lang.test_python_relations import context_for

    ctx = context_for(
        {
            "src/pkg/__init__.py": "",
            "lib/pkg/__init__.py": "",
            "src/pkg/mod.py": "def h(): pass\n",
            "lib/pkg/mod.py": "def other(): pass\n",
            "main.py": "from pkg.mod import h\ndef caller(): h()\n",
        }
    )
    source = next(f for f in ctx.files if f.file == "main.py")
    imported = next(b for b in source.scan.bindings if b.kind == "import_symbol")
    result = PythonBindings(ctx).resolve_import("main.py", imported)
    assert result.status == "ambiguous" and len(result.symbol_ids) == 1


def _span(line):
    return SourceSpan(line, 0, line, 8)


def _scope(scope_id, parent, kind):
    return ScopeFact(scope_id, parent, kind, SourceSpan(1, 0, 100, 0))


def _decl(symbol_id, lexical_name, line, kind="function"):
    return symbol_id, Declaration(
        lexical_name.rsplit(".", 1)[-1],
        kind,
        line=line,
        qualified_name=lexical_name,
        definition_span=_span(line),
    )


def _defined(scope, lexical_name, line, *, conditional=False):
    return BindingFact(
        scope,
        lexical_name.rsplit(".", 1)[-1],
        "declaration",
        lexical_name,
        _span(line),
        DeclarationKey(lexical_name, line, 0),
        conditional=conditional,
    )


def _binding(name, target, kind, *, line=2, scope="module", level=0, imported_module=""):
    return BindingFact(
        scope,
        name,
        kind,
        target,
        _span(line),
        relative_level=level,
        imported_module=imported_module,
        parameter_kind="positional" if kind == "parameter" else "",
    )


def _source(path, file_id, declarations=(), bindings=(), scopes=()):
    scope_facts = (_scope("module", None, "module"), *scopes)
    symbols = tuple(IndexedDeclaration(i, path, decl) for i, decl in declarations)
    scan = ScanResult(tuple(s.declaration for s in symbols), scopes=scope_facts, bindings=bindings)
    return IndexedSource(path, file_id, scan, symbols)


def _index(*files):
    return PythonBindings(RelationContext(tuple(d for f in files for d in f.declarations), files))


def _use(name, *, scope="module", qualifier="", line=40, kind="calls"):
    return UseFact(scope, kind, name, _span(line), qualifier=qualifier)


def test_absolute_relative_and_aliased_imports_resolve_project_targets():
    module_import = _binding("m", "pkg.mod", "import_module", imported_module="pkg.mod")
    from_import = _binding(
        "execute", "mod.run", "import_symbol", level=1, imported_module="mod", line=3
    )
    from_local = _binding("local", "mod", "import_symbol", level=1, line=4)
    load_nested = _binding("pkg", "pkg", "import_module", imported_module="pkg.mod", line=5)
    caller = _source(
        "src/pkg/entry.py", 1, bindings=(module_import, from_import, from_local, load_nested)
    )
    project = _index(
        caller,
        _source("src/pkg/__init__.py", 2),
        _source("src/pkg/mod.py", 3, (_decl(4, "run", 3),), (_defined("module", "run", 3),)),
    )

    assert project.resolve_import(caller.file, module_import).module_file_ids == (3,)
    assert project.resolve_import(caller.file, load_nested).module_file_ids == (3,)
    assert project.resolve_import(caller.file, from_import).symbol_ids == (4,)
    assert project.resolve_import(caller.file, from_local).module_file_ids == (3,)
    for qualifier in ("m", "((m))", "((pkg).mod)", "pkg . mod", "local"):
        assert project.resolve_use(caller.file, _use("run", qualifier=qualifier)).symbol_ids == (4,)
    assert project.resolve_use(caller.file, _use("execute")).symbol_ids == (4,)


def test_init_and_src_layout_have_stable_module_identity():
    caller = _source("entry.py", 1)
    for parent in ("", "src/", "lib/"):
        package = _source(f"{parent}pkg/__init__.py", 2)
        module = _source(f"{parent}pkg/mod.py", 3)
        project = _index(caller, package, module)
        assert project.resolve_import(
            caller.file, _binding("pkg", "pkg", "import_module")
        ).module_file_ids == (2,)
        assert project.resolve_import(
            caller.file, _binding("m", "pkg.mod", "import_module")
        ).module_file_ids == (3,)

    project = _index(
        caller,
        _source("src/pkg/__init__.py", 2),
        _source("lib/pkg/__init__.py", 7),
        _source("src/pkg/mod.py", 6),
        _source("lib/pkg/mod.py", 3),
    )
    result = project.resolve_import(caller.file, _binding("m", "pkg.mod", "import_module"))
    assert result.status == "ambiguous"
    assert result.module_file_ids == (3, 6)


@pytest.mark.parametrize("name", ["json", "logging", "types", "utils.json"])
def test_regular_package_boundary_does_not_alias_stdlib_imports(name):
    project = _index(
        _source("entry.py", 1),
        _source("lib/ansible/__init__.py", 2),
        _source("lib/ansible/utils/__init__.py", 3),
        *(
            _source(f"lib/ansible/utils/{mod}.py", i)
            for i, mod in enumerate(("json", "logging", "types"), 4)
        ),
    )
    assert (
        project.resolve_import("entry.py", _binding("m", name, "import_module")).status
        == "unresolved"
    )
    assert project.resolve_import(
        "entry.py", _binding("m", "ansible.utils.json", "import_module")
    ).module_file_ids == (4,)


def test_real_top_level_json_module_can_resolve():
    project = _index(_source("entry.py", 1), _source("json.py", 2))
    assert project.resolve_import(
        "entry.py", _binding("json", "json", "import_module")
    ).module_file_ids == (2,)


def test_namespace_segments_are_not_arbitrarily_promoted_to_roots():
    project = _index(_source("entry.py", 1), _source("src/space/mod.py", 2))
    assert (
        project.resolve_import("entry.py", _binding("m", "space.mod", "import_module")).status
        == "unresolved"
    )
    assert project.resolve_import(
        "entry.py", _binding("m", "src.space.mod", "import_module")
    ).module_file_ids == (2,)


def test_namespace_gap_does_not_strip_outer_regular_package():
    project = _index(
        _source("entry.py", 1),
        _source("lib/pkg/__init__.py", 2),
        _source("lib/pkg/ns/sub/__init__.py", 3),
    )
    assert (
        project.resolve_import("entry.py", _binding("m", "sub", "import_module")).status
        == "unresolved"
    )
    result = project.resolve_import("entry.py", _binding("m", "pkg.ns.sub", "import_module"))
    assert result.status == "resolved"
    assert result.module_file_ids == (3,)
    assert result.provenance == "package_boundary"


def test_parameter_and_assignment_shadow_import_alias():
    alias = _binding("alias", "dep.run", "import_symbol", imported_module="dep")
    outer = _binding("again", "dep.run", "import_symbol", scope="outer", imported_module="dep")
    bindings = (
        alias,
        outer,
        _binding("alias", "", "parameter", scope="parameter", line=6),
        _binding("alias", "", "assignment", scope="assigned", line=60),
        _binding("alias", "", "global", scope="global_fn", line=12),
        _binding("again", "", "nonlocal", scope="inner", line=12),
        _binding("alias", "", "nonlocal", scope="inner", line=12),
    )
    scopes = tuple(
        _scope(name, "module", "function")
        for name in ("parameter", "assigned", "global_fn", "outer")
    )
    caller = _source(
        "entry.py", 1, bindings=bindings, scopes=(*scopes, _scope("inner", "outer", "function"))
    )
    dep = _source("dep.py", 2, (_decl(3, "run", 1),), (_defined("module", "run", 1),))
    project = _index(caller, dep)
    for scope in ("parameter", "assigned", "inner"):
        assert project.resolve_use(caller.file, _use("alias", scope=scope)).status == "unresolved"
    assert project.resolve_use(caller.file, _use("alias", scope="global_fn")).symbol_ids == (3,)
    assert project.resolve_use(caller.file, _use("again", scope="inner")).symbol_ids == (3,)


@pytest.mark.parametrize("with_module_helper", [True, False])
def test_bare_method_call_resolves_module_helper_not_sibling(with_module_helper):
    class_scope = "S@3:0"
    method_scope = "S.run@12:0"
    scopes = (
        _scope(class_scope, "module", "class"),
        _scope(method_scope, class_scope, "function"),
        _scope("nested", method_scope, "function"),
    )
    declarations = (
        _decl(2, "S", 3, "class"),
        _decl(3, "S.helper", 5, "method"),
        _decl(4, "S.run", 12, "method"),
    )
    bindings = (
        _defined("module", "S", 3),
        _defined(class_scope, "S.helper", 5),
        _defined(class_scope, "S.run", 12),
        _binding("self", "", "parameter", scope=method_scope, line=12),
    )
    if with_module_helper:
        declarations += (_decl(5, "helper", 2),)
        bindings += (_defined("module", "helper", 2),)
    caller = _source("entry.py", 1, declarations, bindings, scopes)
    project = _index(caller)
    for scope in (method_scope, "nested"):
        assert project.resolve_use(caller.file, _use("helper", scope=scope)).symbol_ids == (
            (5,) if with_module_helper else ()
        )
        for qualifier in ("self", "(S)"):
            assert project.resolve_use(
                caller.file, _use("helper", scope=scope, qualifier=qualifier)
            ).symbol_ids == (3,)


def test_repeated_definitions_are_ambiguous_without_location_evidence():
    scope = "S@3:0"
    caller = _source(
        "entry.py",
        1,
        (
            _decl(2, "S", 3, "class"),
            _decl(9, "S.value", 5, "method"),
            _decl(4, "S.value", 8, "method"),
        ),
        (_defined("module", "S", 3), _defined(scope, "S.value", 5), _defined(scope, "S.value", 8)),
        (_scope(scope, "module", "class"),),
    )
    project = _index(caller)
    result = project.resolve_use(caller.file, _use("value", qualifier="S"))
    assert result.status == "ambiguous"
    assert result.symbol_ids == (4, 9)
    assert project.resolve_use(caller.file, _use("value", scope=scope, line=6)).symbol_ids == (9,)


def test_star_import_and_dynamic_receiver_do_not_guess_project_symbol():
    caller = _source(
        "entry.py", 1, bindings=(_binding("*", "dep.*", "import_symbol", imported_module="dep"),)
    )
    dep = _source("dep.py", 2, (_decl(3, "run", 1),), (_defined("module", "run", 1),))
    project = _index(caller, dep)
    for qualifier in ("", "dep()", "dep[0]", "dep + dep", "dep..mod"):
        result = project.resolve_use(caller.file, _use("run", qualifier=qualifier))
        assert result.status in {"unresolved", "ambiguous"}
        assert not result.symbol_ids
        assert not result.module_file_ids


def test_base_resolves_imported_class_only():
    cls = _binding("Parent", "dep.S", "import_symbol", imported_module="dep")
    run = _binding("run", "dep.run", "import_symbol", imported_module="dep")
    caller = _source("entry.py", 1, bindings=(cls, run))
    dep = _source(
        "dep.py",
        2,
        (_decl(3, "S", 1, "class"), _decl(4, "run", 2)),
        (_defined("module", "S", 1), _defined("module", "run", 2)),
    )
    project = _index(caller, dep)
    assert project.resolve_base(caller.file, _use("Parent", kind="base")).symbol_ids == (3,)
    assert project.resolve_base(caller.file, _use("run", kind="base")).status == "unresolved"


def test_unaliased_import_can_reach_loaded_ancestor_modules():
    binding = _binding("pkg", "pkg", "import_module", imported_module="pkg.sub.deep")
    caller = _source("entry.py", 1, bindings=(binding,))
    project = _index(
        caller,
        _source("src/pkg/__init__.py", 2),
        _source(
            "src/pkg/sub/__init__.py", 3, (_decl(4, "run", 1),), (_defined("module", "run", 1),)
        ),
        _source("src/pkg/sub/deep.py", 5),
        _source("lib/pkg/__init__.py", 8),
        _source(
            "lib/pkg/sub/__init__.py", 6, (_decl(7, "run", 1),), (_defined("module", "run", 1),)
        ),
    )
    assert project.resolve_use(caller.file, _use("run", qualifier="pkg.sub")).symbol_ids == (4,)


@pytest.mark.parametrize("receiver_kind", ["lambda", "staticmethod"])
def test_lambdas_and_static_methods_do_not_imply_a_typed_receiver(receiver_kind):
    class_scope = "S@3:0"
    callable_scope = "S.run@12:0"
    method_id, method = _decl(4, "S.run", 12, "method")
    if receiver_kind == "staticmethod":
        method = replace(method, modifiers=frozenset({"staticmethod"}))
    declarations = (_decl(2, "S", 3, "class"), _decl(3, "S.helper", 5, "method"))
    if receiver_kind != "lambda":
        declarations += ((method_id, method),)
    caller = _source(
        "entry.py",
        1,
        declarations,
        (
            _defined("module", "S", 3),
            _defined(class_scope, "S.helper", 5),
            _binding("self", "", "parameter", scope=callable_scope, line=12),
        ),
        (
            _scope(class_scope, "module", "class"),
            _scope(
                callable_scope, class_scope, "lambda" if receiver_kind == "lambda" else "function"
            ),
        ),
    )
    assert (
        _index(caller)
        .resolve_use(caller.file, _use("helper", scope=callable_scope, qualifier="self"))
        .status
        == "unresolved"
    )


def test_relative_import_deduplicates_package_views_and_preserves_distinct_matches():
    binding = _binding("mod", "mod", "import_symbol", level=1)
    caller = _source("src/pkg/entry.py", 1, bindings=(binding,))
    package = _source("src/pkg/__init__.py", 2)
    module = _source("src/pkg/mod.py", 3)
    other_package = _source("src/pkg/mod/__init__.py", 4)
    assert _index(caller, package, module).resolve_import(caller.file, binding).status == "resolved"
    result = _index(caller, package, module, other_package).resolve_import(caller.file, binding)
    assert result.status == "ambiguous"
    assert result.module_file_ids == (3, 4)


def test_bare_deferred_conditional_definitions_preserve_ambiguous_targets():
    caller = _source(
        "entry.py",
        1,
        (_decl(8, "helper", 3), _decl(5, "helper", 7)),
        (
            _defined("module", "helper", 3, conditional=True),
            _defined("module", "helper", 7, conditional=True),
        ),
        (_scope("run@10:0", "module", "function"),),
    )
    result = _index(caller).resolve_use(caller.file, _use("helper", scope="run@10:0"))
    assert result.status == "ambiguous"
    assert result.symbol_ids == (5, 8)


@pytest.mark.parametrize("same_module_name", [True, False])
def test_import_alternatives_keep_identifiable_final_targets(same_module_name):
    first = _binding("m", "pkg.a", "import_module")
    last = _binding("m", "pkg.b", "import_module", line=3)
    caller = _source(
        "entry.py",
        1,
        bindings=(first,) if same_module_name else (first, last),
        scopes=(_scope("run", "module", "function"),),
    )
    primary = _source("src/pkg/a.py", 3, (_decl(4, "run", 1),), (_defined("module", "run", 1),))
    secondary_path = "lib/pkg/a.py" if same_module_name else "lib/pkg/b.py"
    secondary = _source(secondary_path, 8, (_decl(7, "run", 1),), (_defined("module", "run", 1),))
    packages = (_source("src/pkg/__init__.py", 2), _source("lib/pkg/__init__.py", 6))
    for second in (secondary, replace(secondary, declarations=(), scan=ScanResult(()))):
        project = _index(caller, *packages, primary, second)
        assert project.resolve_use(caller.file, _use("m", scope="run")).module_file_ids == (3, 8)
        result = project.resolve_use(caller.file, _use("run", scope="run", qualifier="m"))
        assert result.status == "ambiguous"
        assert result.symbol_ids == ((4, 7) if second.declarations else (4,))


@pytest.mark.parametrize("attribute_kind", ["assignment", "unknown", "wildcard"])
def test_from_import_does_not_replace_package_attributes_with_child_files(attribute_kind):
    import_fact = _binding("a", "pkg.a", "import_symbol", imported_module="pkg")
    if attribute_kind == "assignment":
        declarations = (_decl(4, "a", 3, "variable"),)
        binding = replace(_defined("module", "a", 3), kind="assignment")
    elif attribute_kind == "unknown":
        declarations = ()
        binding = _binding("a", "", "assignment")
    else:
        declarations = ()
        binding = _binding("*", "external.*", "import_symbol")
    project = _index(
        _source("entry.py", 1),
        _source("pkg/__init__.py", 2, declarations, (binding,)),
        _source("pkg/a.py", 3),
    )
    result = project.resolve_import("entry.py", import_fact)
    assert not result.module_file_ids
    assert result.symbol_ids == ((4,) if attribute_kind == "assignment" else ())


def test_from_import_considers_package_attributes_and_child_files_per_root():
    fact = _binding("a", "pkg.a", "import_symbol", imported_module="pkg")
    project = _index(
        _source("entry.py", 1),
        _source("src/pkg/__init__.py", 2, (_decl(4, "a", 3),), (_defined("module", "a", 3),)),
        _source("src/pkg/a.py", 3),
        _source("lib/pkg/__init__.py", 5),
        _source("lib/pkg/a.py", 6),
    )
    result = project.resolve_import("entry.py", fact)
    assert result.status == "ambiguous"
    assert result.symbol_ids == (4,)
    assert result.module_file_ids == (6,)


@pytest.mark.parametrize("barrier", ["none", "assignment", "conditional", "wildcard"])
def test_later_package_import_retains_only_proven_loaded_children(barrier):
    first = _binding("pkg", "pkg", "import_module", imported_module="pkg.a", line=1)
    last = _binding("pkg", "pkg", "import_module", imported_module="pkg.b", line=3)
    bindings = {
        "none": (first, last),
        "assignment": (first, _binding("pkg", "", "assignment"), last),
        "conditional": (replace(first, conditional=True), last),
        "wildcard": (first, _binding("*", "external.*", "import_symbol"), last),
    }[barrier]
    caller = _source("entry.py", 1, bindings=bindings)
    project = _index(
        caller,
        _source("pkg/__init__.py", 2),
        _source("pkg/b.py", 3),
        _source("pkg/a.py", 4, (_decl(5, "run", 1),), (_defined("module", "run", 1),)),
        _source("pkg/c.py", 6, (_decl(7, "run", 1),), (_defined("module", "run", 1),)),
    )
    assert project.resolve_use(caller.file, _use("run", qualifier="pkg.a")).symbol_ids == (
        (5,) if barrier == "none" else ()
    )
    assert not project.resolve_use(caller.file, _use("run", qualifier="pkg.c")).symbol_ids


@pytest.mark.slow
@pytest.mark.parametrize(
    ("parameters", "expected"),
    [
        ("self", "resolved"),
        ("self: S", "resolved"),
        ("*self", "unresolved"),
        ("*, self", "unresolved"),
        ("**self", "unresolved"),
        ("other, self", "unresolved"),
    ],
)
def test_real_method_receiver_requires_first_positional_parameter(parameters, expected):
    scan = scan_python(
        f"class S:\n    def helper(self): pass\n    def run({parameters}):\n        self.helper()\n"
    )
    path = "entry.py"
    symbols = tuple(
        IndexedDeclaration(i, path, decl) for i, decl in enumerate(scan.declarations, 2)
    )
    project = _index(IndexedSource(path, 1, scan, symbols))
    (use,) = [use for use in scan.uses if use.kind == "calls" and use.name == "helper"]
    assert project.resolve_use(path, use).status == expected

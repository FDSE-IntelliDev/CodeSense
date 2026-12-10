"""Extract Python declarations and lexical facts from a single tree-sitter parse."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from codesense.lang.base import (
    AnnotationUse,
    BindingFact,
    Declaration,
    DeclarationKey,
    Invocation,
    ParserUnavailableError,
    ScanDiagnostic,
    ScanDiagnostics,
    ScanResult,
    ScopeFact,
    SourceSpan,
    UseFact,
)

if TYPE_CHECKING:
    from tree_sitter import Node

_DEFINITIONS = frozenset({"class_definition", "function_definition"})
_PYTHON_BODY_NOISE = frozenset({"self", "cls", "None", "True", "False"})
_CONDITIONAL_STATEMENTS = frozenset(
    {"if_statement", "match_statement", "try_statement", "while_statement", "with_statement"}
)
_RECOVERY_CONTAINERS = frozenset(
    {
        "block",
        "case_clause",
        "elif_clause",
        "else_clause",
        "except_clause",
        "expression_statement",
        "finally_clause",
    }
)
_TARGET_LISTS = frozenset(
    {
        "as_pattern_target",
        "dictionary_splat_pattern",
        "expression_list",
        "list",
        "list_pattern",
        "list_splat_pattern",
        "parenthesized_expression",
        "pattern_list",
        "tuple",
        "tuple_pattern",
    }
)


class PythonDeclarationScanner:
    """Keep parser setup separate from scanning, including for injected parsers."""

    def __init__(self, parser: object) -> None:
        self._parser = parser

    @classmethod
    def for_python(cls) -> PythonDeclarationScanner:
        """Load the optional grammar on demand and report dependency failures."""
        try:
            from tree_sitter_languages import get_parser

            parser = get_parser("python")
        except Exception as exc:
            raise ParserUnavailableError("python", str(exc)) from exc
        return cls(parser)

    def scan(self, source: str, *, path: str = "") -> ScanResult:
        """Return file-local facts, without using the path to qualify lexical names."""
        data = source.encode("utf-8")
        tree = self._parser.parse(data)  # type: ignore[attr-defined]
        return _Scan(data).run(tree.root_node)


def _span(node: Node) -> SourceSpan:
    """Translate tree-sitter's zero-based rows while keeping byte columns."""
    row, column = node.start_point
    end_row, end_column = node.end_point
    return SourceSpan(row + 1, column, end_row + 1, end_column)


def _key(lexical_name: str, node: Node) -> DeclarationKey:
    """Preserve every definition position, including repeated names in one scope."""
    row, column = node.start_point
    return DeclarationKey(lexical_name, row + 1, column)


def _scope_id(key: DeclarationKey) -> str:
    """Give each function or class occurrence its own file-local scope."""
    return f"{key.lexical_name}@{key.definition_line}:{key.definition_column}"


def _qualified(container: str, name: str) -> str:
    """Construct the lexical name within this file."""
    return f"{container}.{name}" if container else name


def _store_parts(node: Node) -> Iterator[Node]:
    """Unpack store patterns into individual names and evaluated store locations."""
    if node.type in _TARGET_LISTS:
        for child in node.named_children:
            yield from _store_parts(child)
    elif not node.is_missing:
        yield node


def _unparenthesized(node: Node) -> Node:
    """Strip transparent grouping while preserving tuples and other expressions."""
    while node.type == "parenthesized_expression":
        children = [child for child in node.named_children if child.type != "comment"]
        if len(children) != 1:
            break
        node = children[0]
    return node


@dataclass(frozen=True, slots=True)
class _Context:
    """Separate the lexical container from the owner of the evaluated expression."""

    scope: ScopeFact
    container: str = ""
    owner: DeclarationKey | None = None
    conditional: bool = False
    walrus_scope: ScopeFact | None = None
    in_body: bool = False


class _Scan:
    """Accumulate findings for one file without retaining tree-sitter nodes."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.declarations: list[Declaration] = []
        self.scopes: list[ScopeFact] = []
        self.bindings: list[BindingFact] = []
        self.uses: list[UseFact] = []
        self.diagnostics: list[ScanDiagnostic] = []
        self.calls: dict[DeclarationKey, list[Invocation]] = defaultdict(list)
        self.body_identifiers: dict[DeclarationKey, dict[str, None]] = defaultdict(dict)
        self.body_literals: dict[DeclarationKey, dict[str, None]] = defaultdict(dict)
        self._docstring_spans: set[tuple[int, int]] = set()
        self.recovered = 0
        self.skipped = 0

    def run(self, root: Node) -> ScanResult:
        """Walk statements in source order and finalize per-declaration body facts."""
        self.scopes.append(ScopeFact("module", None, "module", _span(root)))
        context = _Context(self.scopes[0])
        for child in root.children:
            self.walk(child, context)
        declarations = []
        for declaration in self.declarations:
            definition = declaration.definition_span
            assert definition is not None
            key = DeclarationKey(declaration.qualified_name, definition.line, definition.column)
            calls = self.calls.get(key)
            body_idents = self.body_identifiers.get(key)
            body_lits = self.body_literals.get(key)
            if calls or body_idents or body_lits:
                declarations.append(
                    replace(
                        declaration,
                        calls=tuple(calls) if calls else declaration.calls,
                        body_identifiers=tuple(body_idents) if body_idents else (),
                        body_literals=tuple(body_lits) if body_lits else (),
                    )
                )
            else:
                declarations.append(declaration)
        return ScanResult(
            tuple(declarations),
            scopes=tuple(self.scopes),
            bindings=tuple(self.bindings),
            uses=tuple(self.uses),
            diagnostics=ScanDiagnostics(tuple(self.diagnostics), self.recovered, self.skipped),
        )

    def record_body_identifier(self, spelling: str, context: _Context) -> None:
        """Attribute direct body identifiers without crossing nested declaration scopes."""
        if (
            not context.in_body
            or context.owner is None
            or len(spelling) < 2
            or spelling in _PYTHON_BODY_NOISE
        ):
            return
        self.body_identifiers[context.owner].setdefault(spelling, None)

    def record_body_literal(self, literal: str, context: _Context) -> None:
        """Attribute direct body string/bytes literals to their owning declaration."""
        if not context.in_body or context.owner is None or not literal:
            return
        self.body_literals[context.owner].setdefault(literal, None)

    def text(self, node: Node) -> str:
        """Decode a slice of the one UTF-8 input buffer."""
        return self.data[node.start_byte : node.end_byte].decode("utf-8")

    def bind(
        self,
        node: Node,
        context: _Context,
        kind: str,
        target: str = "",
        *,
        parameter_kind: str = "",
    ) -> None:
        """Record a binding in the environment of the source occurrence."""
        self.bindings.append(
            BindingFact(
                context.scope.scope_id,
                self.text(node),
                kind,
                target,
                _span(node),
                context.owner,
                conditional=context.conditional,
                parameter_kind=parameter_kind,
            )
        )

    def use(self, node: Node, context: _Context, kind: str, target_kind: str = "") -> bool:
        """Emit a bare or qualified use. Complex callees are traversed separately."""
        if node.has_error:
            return False
        qualifier = ""
        name = node
        if node.type == "attribute":
            receiver = node.child_by_field_name("object")
            name = node.child_by_field_name("attribute")
            assert receiver is not None and name is not None
            qualifier = self.text(receiver)
        elif node.type != "identifier":
            return False
        span = _span(name)
        spelling = self.text(name)
        self.uses.append(
            UseFact(
                context.scope.scope_id, kind, spelling, span, context.owner, qualifier, target_kind
            )
        )
        self.record_body_identifier(spelling, context)
        if (
            kind == "calls"
            and context.owner is not None
            and context.scope.scope_id == _scope_id(context.owner)
        ):
            self.calls[context.owner].append(Invocation(spelling, qualifier, span.line))
        return True

    def diagnose(self, node: Node) -> None:
        """Find outermost error or missing nodes when skipping a damaged fragment."""
        if node.is_error or node.is_missing:
            code = "error" if node.is_error else "missing"
            self.diagnostics.append(ScanDiagnostic(code, _span(node), node.type))
        elif node.has_error:
            for child in node.children:
                self.diagnose(child)

    def skip_definition(self, node: Node) -> None:
        """Count definitions whose headers cannot establish a declaration identity."""
        self.skipped += 1
        self.diagnostics.append(ScanDiagnostic("skipped_declaration", _span(node)))

    def walk(self, node: Node, context: _Context) -> None:
        """Dispatch special forms and recurse over ordinary statements and expressions."""
        kind = node.type
        if node.is_error or node.is_missing:
            self.diagnose(node)
            if node.is_error and any(child.type in {"def", "class"} for child in node.children):
                self.skip_definition(node)
        elif kind in _DEFINITIONS:
            self.definition(node, node, context)
        elif kind == "decorated_definition":
            definition = node.child_by_field_name("definition")
            if definition is None:
                self.diagnose(node)
                self.skip_definition(node)
            else:
                self.definition(definition, node, context)
        elif kind in {"import_statement", "import_from_statement"}:
            self.imports(node, context)
        elif kind in {"global_statement", "nonlocal_statement"}:
            for child in node.named_children:
                if child.type == "identifier":
                    self.bind(child, context, kind.removesuffix("_statement"))
                else:
                    self.walk(child, context)
        elif kind in {
            "assignment",
            "augmented_assignment",
            "named_expression",
            "for_statement",
            "as_pattern",
        }:
            self.assignment(node, context)
        elif kind == "lambda":
            self.lambda_scope(node, context)
        elif kind in {
            "list_comprehension",
            "set_comprehension",
            "dictionary_comprehension",
            "generator_expression",
        }:
            self.comprehension(node, context)
        elif kind in _CONDITIONAL_STATEMENTS:
            self.conditional_children(node, context)
        elif node.has_error and kind not in _RECOVERY_CONTAINERS:
            self.diagnose(node)
        elif kind == "delete_statement":
            for group in node.named_children:
                for part in _store_parts(group):
                    if part.type == "identifier":
                        # A deletion invalidates any earlier identity for this name.
                        self.bind(part, context, "deletion")
                    self.store_reads(part, context)
        elif kind == "call":
            callee = node.child_by_field_name("function")
            target = _unparenthesized(callee) if callee is not None else None
            if target is not None and self.use(target, context, "calls"):
                if target.type == "attribute":
                    self.walk(target.child_by_field_name("object"), context)
                for child in node.children:
                    if child != callee:
                        self.walk(child, context)
            else:
                self.children(node, context)
        elif kind == "attribute" and self.use(node, context, "references"):
            self.walk(node.child_by_field_name("object"), context)
        elif kind == "identifier":
            self.use(node, context, "references")
        elif kind == "keyword_argument":
            keyword = node.child_by_field_name("name")
            for child in node.children:
                if child != keyword:
                    self.walk(child, context)
        elif kind == "string":
            if (node.start_byte, node.end_byte) not in self._docstring_spans:
                parts = [
                    self.text(child)
                    for child in node.named_children
                    if child.type == "string_content"
                ]
                if parts:
                    self.record_body_literal(" ".join(parts).strip(), context)
            for child in node.named_children:
                if child.type == "interpolation":
                    self.walk(child, context)
        elif kind != "comment" and node.is_named:
            self.children(node, context)

    def children(self, node: Node, context: _Context) -> None:
        """Visit immediate children, including anonymous missing nodes."""
        for child in node.children:
            self.walk(child, context)

    def conditional_children(self, node: Node, context: _Context) -> None:
        """Mark branch bindings while keeping always-evaluated expressions in place."""
        field = "subject" if node.type == "match_statement" else "condition"
        condition = node.child_by_field_name(field)
        branch = replace(context, conditional=True)
        for child in node.children:
            self.walk(child, context if child == condition else branch)

    def new_scope(self, node: Node, context: _Context, kind: str, key: DeclarationKey) -> ScopeFact:
        """Use the lexical name and the definition's position as the scope identity."""
        scope = ScopeFact(_scope_id(key), context.scope.scope_id, kind, _span(node))
        self.scopes.append(scope)
        return scope

    def definition(self, node: Node, display: Node, context: _Context) -> None:
        """Validate the header, then evaluate header and body in distinct scopes."""
        name = node.child_by_field_name("name")
        body = node.child_by_field_name("body")
        colon = next((child for child in node.children if child.type == ":"), None)
        valid_header = (
            name is not None
            and name.type == "identifier"
            and not name.has_error
            and body is not None
            and colon is not None
            and not colon.is_missing
            and all(
                not child.has_error
                for child in node.children
                if child.start_byte < colon.start_byte
            )
        )
        if not valid_header:
            self.diagnose(display)
            self.skip_definition(node)
            return
        assert name is not None and body is not None and colon is not None

        spelling = self.text(name)
        lexical_name = _qualified(context.container, spelling)
        key = _key(lexical_name, node)
        enclosing = replace(context, owner=key, in_body=False)
        is_class = node.type == "class_definition"
        scope = self.new_scope(node, context, "class" if is_class else "function", key)
        inner = _Context(scope, lexical_name, key, in_body=False)
        kind = "class" if is_class else "method" if context.scope.kind == "class" else "function"
        span = _span(display)
        decorators = self.decorators(display, enclosing, spelling, kind)
        bases = node.child_by_field_name("superclasses")
        supertypes = self.bases(bases, enclosing) if bases is not None else ()
        signature = self.data[node.start_byte : colon.end_byte].decode("utf-8")
        doc = self.docstring(body, mark_skip=True)
        self.declarations.append(
            Declaration(
                spelling,
                kind,
                span.line,
                span.end_line,
                context.container,
                signature,
                doc,
                frozenset({"async"}) if node.children[0].type == "async" else frozenset(),
                decorators,
                supertypes=supertypes,
                column=span.column,
                end_column=span.end_column,
                qualified_name=lexical_name,
                definition_span=_span(node),
                parse_status="recovered" if display.has_error else "complete",
            )
        )
        self.recovered += display.has_error
        self.bind(name, enclosing, "declaration", lexical_name)
        parameters = node.child_by_field_name("parameters")
        if parameters is not None:
            self.parameters(parameters, enclosing, inner)
        returns = node.child_by_field_name("return_type")
        if returns is not None:
            self.walk(returns, enclosing)
        # Recovery can put an invalid first body statement beside the block.
        for child in node.children:
            if child.start_byte >= colon.end_byte and child != body:
                self.diagnose(child)
        self.walk(body, replace(inner, in_body=True))

    def docstring(self, body: Node, *, mark_skip: bool = False) -> str:
        """Read the immediate opening string statement without interpreting source."""
        statement = next((child for child in body.named_children if child.type != "comment"), None)
        if statement is None or statement.type != "expression_statement":
            return ""
        fragments = statement.named_children
        if len(fragments) != 1:
            return ""
        literal = _unparenthesized(fragments[0])
        strings = literal.named_children if literal.type == "concatenated_string" else (literal,)
        contents = []
        for string in strings:
            if string.type != "string" or string.has_error:
                return ""
            children = string.named_children
            if not children or any(c.type == "interpolation" for c in children):
                return ""
            if self.text(children[0]).lower().startswith(("b", "f")):
                return ""
            contents.append("".join(self.text(c) for c in children if c.type == "string_content"))
        if mark_skip:
            for string in strings:
                self._docstring_spans.add((string.start_byte, string.end_byte))
        return "".join(contents)

    def decorators(
        self, display: Node, context: _Context, name: str, kind: str
    ) -> tuple[AnnotationUse, ...]:
        """Keep source spellings and evaluate each decorator in the enclosing scope."""
        if display.type != "decorated_definition":
            return ()
        annotations = []
        for decorator in display.named_children:
            if decorator.type != "decorator":
                if decorator.is_error or decorator.is_missing:
                    self.diagnose(decorator)
                continue
            if decorator.has_error:
                self.diagnose(decorator)
                continue
            expression = next(
                (child for child in decorator.named_children if child.type != "comment"), None
            )
            if expression is None:
                continue
            callee = expression
            args = ""
            if expression.type == "call":
                callee = expression.child_by_field_name("function")
                arguments = expression.child_by_field_name("arguments")
                if arguments is not None and arguments.type == "argument_list":
                    args = self.text(arguments)[1:-1]
            if callee is not None:
                annotations.append(
                    AnnotationUse(self.text(callee), args, kind, name, _span(decorator).line)
                )
            self.walk(expression, context)
        return tuple(annotations)

    def bases(self, arguments: Node, context: _Context) -> tuple[str, ...]:
        """Keep positional base expressions and emit base uses for recognizable targets."""
        names = []
        for base in arguments.named_children:
            if base.type not in {"comment", "keyword_argument", "dictionary_splat"}:
                names.append(self.text(base))
                expression = _unparenthesized(base)
                candidate = (
                    expression.child_by_field_name("value")
                    if expression.type == "subscript"
                    else expression
                )
                if candidate is not None:
                    self.use(_unparenthesized(candidate), context, "base", "class")
            self.walk(base, context)
        return tuple(names)

    def parameters(self, parameters: Node, enclosing: _Context, inner: _Context) -> None:
        """Bind parameters in the callable but read annotations and defaults outside it."""
        keyword_only = False
        for parameter in parameters.named_children:
            if parameter.type == "keyword_separator":
                keyword_only = True
                continue
            target = parameter
            if parameter.type in {"default_parameter", "typed_default_parameter"}:
                target = parameter.child_by_field_name("name")
            elif parameter.type == "typed_parameter":
                target = parameter.named_children[0]
            if target is not None:
                role = "keyword_only" if keyword_only else "positional"
                if target.type == "list_splat_pattern":
                    role = "vararg"
                    keyword_only = True
                elif target.type == "dictionary_splat_pattern":
                    role = "kwarg"
                for name in _store_parts(target):
                    if name.type == "identifier":
                        self.bind(name, inner, "parameter", parameter_kind=role)
            for field in ("type", "value"):
                expression = parameter.child_by_field_name(field)
                if expression is not None:
                    self.walk(expression, enclosing)

    def lambda_scope(self, node: Node, context: _Context) -> None:
        """Keep lambdas out of declarations while preventing their names from leaking."""
        if node.has_error:
            self.diagnose(node)
            return
        key = _key(_qualified(context.container, "<lambda>"), node)
        scope = self.new_scope(node, context, "lambda", key)
        inner = replace(context, scope=scope, conditional=False, walrus_scope=None)
        parameters = node.child_by_field_name("parameters")
        if parameters is not None:
            self.parameters(parameters, context, inner)
        body = node.child_by_field_name("body")
        if body is not None:
            self.walk(body, inner)

    def assignment(self, node: Node, context: _Context) -> None:
        """Bind assignment targets, indexing statement assignments at module/class level."""
        field = {"named_expression": "name", "as_pattern": "alias"}.get(node.type, "left")
        target = node.child_by_field_name(field)
        if node.type != "for_statement" and node.has_error:
            self.diagnose(node)
            if (
                node.type == "assignment"
                and context.scope.kind in {"function", "lambda"}
                and target is not None
                and not target.has_error
            ):
                for part in _store_parts(target):
                    if part.type == "identifier":
                        self.bind(part, context, "assignment")
            return
        iterable = node.child_by_field_name("right") if node.type == "for_statement" else None
        binding_context = (
            replace(context, conditional=True) if node.type == "for_statement" else context
        )
        if node.type == "named_expression" and context.walrus_scope is not None:
            binding_context = replace(context, scope=context.walrus_scope, conditional=True)
        expression_context = binding_context
        if target is not None and target.has_error:
            self.diagnose(target)
        elif target is not None:
            indexed = node.type == "assignment" and context.scope.kind in {"module", "class"}
            parts = tuple(_store_parts(target))
            targets = [part for part in parts if part.type == "identifier"]
            for name in targets:
                if indexed:
                    key = self.variable(node, name, context)
                    if len(targets) == 1:
                        expression_context = replace(context, owner=key, in_body=True)
                else:
                    self.bind(name, binding_context, "assignment")
                    self.record_body_identifier(self.text(name), context)
            if node.type == "augmented_assignment":
                self.walk(target, context)
            else:
                for part in parts:
                    self.store_reads(part, context)
        for child in node.children:
            if child != target:
                self.walk(child, context if child == iterable else expression_context)

    def comprehension(self, node: Node, context: _Context) -> None:
        """Isolate iteration targets; only the first iterable uses the enclosing scope."""
        if node.has_error:
            self.diagnose(node)
            return
        key = _key(_qualified(context.container, f"<{node.type}>"), node)
        scope = ScopeFact(
            _scope_id(key),
            context.scope.scope_id,
            "function",
            _span(node),
            deferred=node.type == "generator_expression",
        )
        self.scopes.append(scope)
        inner = replace(
            context,
            scope=scope,
            conditional=False,
            walrus_scope=context.walrus_scope or context.scope,
        )
        first = True
        body = node.child_by_field_name("body")
        for child in node.named_children:
            if child == body:
                continue
            if child.type != "for_in_clause":
                self.walk(child, inner)
                continue
            iterable = child.child_by_field_name("right")
            if iterable is not None:
                self.walk(iterable, context if first else inner)
            first = False
            target = child.child_by_field_name("left")
            if target is not None:
                for part in _store_parts(target):
                    if part.type == "identifier":
                        self.bind(part, inner, "assignment")
                    else:
                        self.store_reads(part, inner)
        if body is not None:
            self.walk(body, inner)

    def store_reads(self, part: Node, context: _Context) -> None:
        """Evaluate the receiver and index of a store without reading the stored name."""
        if part.type == "attribute":
            self.walk(part.child_by_field_name("object"), context)
        elif part.type == "subscript":
            self.children(part, context)

    def variable(self, node: Node, name: Node, context: _Context) -> DeclarationKey:
        """One field or variable per target, including positions within destructuring."""
        span = _span(node)
        definition = _span(name)
        spelling = self.text(name)
        lexical_name = _qualified(context.container, spelling)
        key = _key(lexical_name, name)
        self.declarations.append(
            Declaration(
                spelling,
                "field" if context.scope.kind == "class" else "variable",
                span.line,
                span.end_line,
                context.container,
                self.text(node),
                column=span.column,
                end_column=span.end_column,
                qualified_name=lexical_name,
                definition_span=definition,
            )
        )
        self.bind(name, replace(context, owner=key), "assignment", lexical_name)
        return key

    def imports(self, node: Node, context: _Context) -> None:
        """Record explicit module/symbol bindings while leaving package resolution to indexing."""
        if node.has_error:
            self.diagnose(node)
            return
        module = node.child_by_field_name("module_name")
        relative_level = 0
        prefix = ""
        module_name = ""
        kind = "import_module"
        if module is not None:
            kind = "import_symbol"
            dotted = module
            if module.type == "relative_import":
                dotted = None
                for part in module.named_children:
                    if part.type == "import_prefix":
                        relative_level = self.text(part).count(".")
                    elif part.type == "dotted_name":
                        dotted = part
            if dotted is not None:
                module_name = self.import_name(dotted)
            if module_name:
                prefix = f"{module_name}."
        for index, child in enumerate(node.children):
            if node.field_name_for_child(index) != "name" and child.type != "wildcard_import":
                continue
            if child.type == "aliased_import":
                name = child.child_by_field_name("name")
                alias = child.child_by_field_name("alias")
                assert name is not None and alias is not None
            else:
                name = child
                alias = None
            raw_name = self.import_name(name)
            bound_name = self.text(alias) if alias is not None else raw_name.split(".", 1)[0]
            target = bound_name if module is None and alias is None else f"{prefix}{raw_name}"
            self.bindings.append(
                BindingFact(
                    context.scope.scope_id,
                    bound_name,
                    kind,
                    target,
                    _span(alias if alias is not None else name),
                    context.owner,
                    relative_level,
                    context.conditional,
                    raw_name if module is None else module_name,
                )
            )

    def import_name(self, node: Node) -> str:
        """Build semantic import paths from identifier tokens, retaining source spans separately."""
        if node.type == "dotted_name":
            return ".".join(
                self.text(part) for part in node.named_children if part.type == "identifier"
            )
        return self.text(node)

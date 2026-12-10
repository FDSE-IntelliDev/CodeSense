"""Run a model-generated query script.

The compiled artifact is code, so running it means executing model output.
This module is the gate: an AST whitelist first, then execution in a
restricted namespace.

**Control flow is permitted.** QL is built on Python precisely for that
expressiveness -- intermediate variables, branching and iterative widening
are what let operators compose into a graph rather than a straight line.
Banning `for` and `while` buys too little determinism to be worth it; the
real hazard is non-termination, and an execution budget handles that.

**This is not a sandbox.** It stops a model writing something wrong --
imports, attribute escapes, file and network access, runaway loops -- not a
deliberate attack. Defending against that needs process isolation.
"""

from __future__ import annotations

import ast
import inspect
import itertools
import sys
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from codesense.ql.operators.select import KNOWN_ELEMENT_KINDS

__all__ = [
    "DEFAULT_POLICY",
    "SAFE_BUILTINS",
    "ScriptError",
    "ScriptPolicy",
    "check",
    "normalize_script_contracts",
    "run_script",
    "validate_script",
]

#: Builtins available to the script. All pure; no IO, no reflection.
#:
#: **The whitelist and what is actually provided must share one source.**
#: Learned the hard way: `set` was whitelisted but never put in the
#: execution namespace, so entirely correct scripts died on NameError.
BUILTIN_NAMES = (
    "set",
    "sorted",
    "len",
    "min",
    "max",
    "sum",
    "abs",
    "round",
    "tuple",
    "list",
    "dict",
    "frozenset",
    "range",
    "enumerate",
    "zip",
    "reversed",
    "any",
    "all",
    "str",
    "int",
    "float",
    "bool",
)

#: Operators and constructors the script may call.
OPERATOR_NAMES = (
    "boost",
    "cohere",
    "eval_unit",
    "match",
    "project",
    "hop",
    "reach",
    "degree",
    "only",
    "top",
    "intent",
    "score_of",
    "QueryUnit",
    "Term",
    "LexicalSatisfier",
    "AnnotationSatisfier",
    "ModifierSatisfier",
)

ALLOWED_CALLS = frozenset(OPERATOR_NAMES) | frozenset(BUILTIN_NAMES)

#: Constructor keywords whose runtime contract is a tuple, but where a model
#: commonly emits one direct constructor call with grouping parentheses and no
#: trailing comma. This deliberately covers only the confirmed singleton-call
#: shape; scalar strings and arbitrary expressions are not rewritten.
_SINGLETON_TUPLE_CONTRACTS = {
    ("QueryUnit", "satisfiers"): frozenset(
        {"LexicalSatisfier", "AnnotationSatisfier", "ModifierSatisfier"}
    ),
    ("LexicalSatisfier", "terms"): frozenset({"Term"}),
    ("AnnotationSatisfier", "units"): frozenset({"Term"}),
}

#: Attributes the script may reach. A fragment's structure is public, but
#: only these -- allowing arbitrary attributes would open escapes such as
#: `ctx.judge._config.api_key`.
ALLOWED_ATTRS = frozenset(
    {
        "nodes",
        "edges",
        "evidence",
        "witnesses",
        "induced",
        "roots",
        "leaves",
        "only_nodes",
        "evidence_for",
        "items",
        "keys",
        "values",
        "name",
        "kind",
        "file",
        "symbol_id",
        "container",
        "signature",
        "doc",
        "modifiers",
        "span",
        "qualified_name",
        "parse_status",
        "definition_line",
        "language",
    }
)

#: Node types that are rejected outright.
#:
#: **Control flow is allowed** -- `for`, `while`, `if` and function
#: definitions all pass. QL is built on Python for that expressiveness:
#: intermediate variables, branching, and iterative widening (chapter 06's
#: trial-and-widen loop can live inside the script) let operators compose
#: into an arbitrary computation graph rather than a straight line.
#:
#: Banning loops buys too little determinism. The real hazard is
#: non-termination, and that belongs to the execution budget (`max_steps`),
#: not to a syntax ban.
#:
#: What remains has no legitimate use in a script and would breach isolation:
FORBIDDEN_NODES = (
    ast.Import,
    ast.ImportFrom,
    ast.ClassDef,
    ast.Global,
    ast.Nonlocal,
    ast.With,
    ast.AsyncWith,
    ast.AsyncFunctionDef,
)

#: Builtins placed in the execution namespace. Shares its source with
#: `BUILTIN_NAMES` so the two cannot drift apart.
SAFE_BUILTINS = {name: getattr(__import__("builtins"), name) for name in BUILTIN_NAMES}

#: The variable a script must produce.
RESULT_NAME = "answer"

#: The default policy, as a module-level singleton rather than constructed in
#: an argument default -- the latter builds a new object on every call and
#: makes the default itself mutable.
DEFAULT_POLICY: ScriptPolicy


#: Virtual filename for generated scripts. Tracing uses it to tell the
#: script's own frames from everything else.
_FILENAME = "<compiled-query>"


class ScriptError(Exception):
    """A script failed the checks, or failed while running."""

    def __init__(self, message: str, *, kind: str = "runtime") -> None:
        super().__init__(message)
        if kind not in {"syntax", "validation", "budget", "runtime"}:
            raise ValueError(f"unknown script error kind: {kind}")
        self.kind = kind


class _BudgetExceeded(Exception):
    """A script exceeded its step budget, usually a loop with no exit."""


@contextmanager
def _step_budget(limit: int) -> Iterator[None]:
    """Count executed lines in the script's own frames.

    Only frames whose filename matches are traced. Operator internals are
    ordinary Python, and tracing them line by line would make a single
    `eval_unit` orders of magnitude slower -- and they are not the hazard.
    """
    counter = itertools.count()

    def trace_lines(frame: Any, event: str, arg: Any) -> Any:
        if next(counter) > limit:
            raise _BudgetExceeded(f"script ran past {limit:,} steps; a loop may not terminate")
        return trace_lines

    def trace_calls(frame: Any, event: str, arg: Any) -> Any:
        return trace_lines if frame.f_code.co_filename == _FILENAME else None

    previous = sys.gettrace()
    sys.settrace(trace_calls)
    try:
        yield
    finally:
        sys.settrace(previous)


@dataclass(frozen=True, slots=True)
class ScriptPolicy:
    """What is permitted. The defaults describe a well-formed compiled script."""

    calls: frozenset[str] = field(default=ALLOWED_CALLS)
    attributes: frozenset[str] = field(default=ALLOWED_ATTRS)
    max_lines: int = 200

    #: How many lines of the script itself may execute. This is the safety
    #: valve that makes allowing loops reasonable -- it stops
    #: non-termination, not loops. Only the script's own frames count;
    #: otherwise one `eval_unit` would exhaust the budget.
    max_steps: int = 200_000


DEFAULT_POLICY = ScriptPolicy()


def check(
    source: str,
    policy: ScriptPolicy | None = None,
    provided: Iterable[str] = (),
) -> ast.Module:
    """Static checks. Raises on failure; never runs something "as best it can".

    ``provided`` names come from the caller's namespace and are all callable
    -- what is in the namespace is the caller's decision, and the whitelist
    governs whether the script can reach anything beyond it.
    """
    policy = policy or DEFAULT_POLICY
    if source.count("\n") > policy.max_lines:
        raise ScriptError(
            f"script exceeds {policy.max_lines} lines; not a compiled query", kind="validation"
        )
    try:
        tree = ast.parse(source)
        # ast.parse accepts context-invalid statements (return/break outside
        # a function/loop). Pure compilation catches these without executing
        # operators and keeps exported native files syntactically runnable.
        compile(tree, _FILENAME, "exec")
    except SyntaxError as exc:
        raise ScriptError(f"syntax error: {exc}", kind="syntax") from exc

    # Names the script defines are callable. The whitelist governs which
    # external capabilities are reachable, not the script's own internals --
    # allowing function definitions but not calls would allow nothing.
    allowed = policy.calls | _bound_names(tree) | frozenset(provided)

    for node in ast.walk(tree):
        if isinstance(node, FORBIDDEN_NODES):
            raise ScriptError(f"{type(node).__name__} is not allowed", kind="validation")
        if isinstance(node, ast.Attribute) and node.attr not in policy.attributes:
            raise ScriptError(f"attribute .{node.attr} is not allowed", kind="validation")
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise ScriptError(f"{node.id} is not allowed", kind="validation")
        if isinstance(node, ast.Call):
            target = node.func
            if isinstance(target, ast.Name) and target.id not in allowed:
                raise ScriptError(f"calling {target.id}() is not allowed", kind="validation")
            if isinstance(target, ast.Attribute) and target.attr not in policy.attributes:
                raise ScriptError(f"calling .{target.attr}() is not allowed", kind="validation")
    return tree


def normalize_script_contracts(source: str) -> str:
    """Wrap known direct singleton constructor arguments in one-item tuples.

    Python parses ``satisfiers=(LexicalSatisfier(...))`` as the satisfier object
    itself; only a trailing comma makes it a tuple. The generated script then
    passes ordinary call-signature validation but fails later when ``eval_unit``
    iterates the field. Use AST positions to repair only the explicitly listed
    constructor/keyword/value-call contracts while preserving comments and all
    unrelated source text.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        # Keep syntax diagnostics in the existing validation path.
        return source

    encoded_lines = [line.encode("utf-8") for line in source.splitlines(keepends=True)]
    line_offsets: list[int] = []
    offset = 0
    for line in encoded_lines:
        line_offsets.append(offset)
        offset += len(line)

    insertions: list[tuple[int, bytes]] = []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
            continue
        constructor = call.func.id
        for keyword in call.keywords:
            if keyword.arg is None or not isinstance(keyword.value, ast.Call):
                continue
            allowed_values = _SINGLETON_TUPLE_CONTRACTS.get((constructor, keyword.arg))
            value = keyword.value
            if (
                not allowed_values
                or not isinstance(value.func, ast.Name)
                or value.func.id not in allowed_values
                or value.end_lineno is None
                or value.end_col_offset is None
            ):
                continue
            start = line_offsets[value.lineno - 1] + value.col_offset
            end = line_offsets[value.end_lineno - 1] + value.end_col_offset
            insertions.extend(((start, b"("), (end, b",)")))

    normalized = source.encode("utf-8")
    for position, text in sorted(insertions, key=lambda item: item[0], reverse=True):
        normalized = normalized[:position] + text + normalized[position:]
    return normalized.decode("utf-8")


def _bound_names(tree: ast.Module) -> frozenset[str]:
    """Names the script binds: functions, assignments, loop and comprehension
    variables."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            found.add(node.name)
            found.update(arg.arg for arg in node.args.args)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Param)):
            found.add(node.id)
        elif isinstance(node, ast.Lambda):
            found.update(arg.arg for arg in node.args.args)
    return frozenset(found)


def validate_script(
    source: str, namespace: Mapping[str, Any], *, policy: ScriptPolicy | None = None
) -> ast.Module:
    """Check syntax, permissions and statically known direct-call signatures.

    Bind AST placeholders against the actual injected callables. Calls using
    ``*args`` or ``**kwargs`` cannot be bound safely without executing code,
    so their argument errors remain runtime errors.
    """
    tree = check(source, policy, provided=namespace.keys())
    local_names = _bound_names(tree)
    diagnostics: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        name = node.func.id
        if name in local_names:
            continue
        if name in {"only", "project", "match"}:
            for keyword in node.keywords:
                if keyword.arg != "kind":
                    continue
                value = keyword.value
                values = (
                    value.elts if isinstance(value, (ast.Tuple, ast.List, ast.Set)) else [value]
                )
                for item in values:
                    if (
                        isinstance(item, ast.Constant)
                        and isinstance(item.value, str)
                        and item.value not in KNOWN_ELEMENT_KINDS
                    ):
                        diagnostics.append(
                            (
                                node.lineno,
                                f"line {node.lineno}: {name}() unknown kind {item.value!r}",
                            )
                        )
        candidate = namespace.get(name)
        if not callable(candidate) or any(isinstance(arg, ast.Starred) for arg in node.args):
            continue
        if any(keyword.arg is None for keyword in node.keywords):
            continue
        try:
            signature = inspect.signature(candidate)
        except (TypeError, ValueError):
            continue
        try:
            signature.bind(
                *(object() for _ in node.args),
                **{keyword.arg: object() for keyword in node.keywords if keyword.arg is not None},
            )
        except TypeError as exc:
            diagnostics.append((node.lineno, f"line {node.lineno}: {name}() {exc}"))
    if diagnostics:
        raise ScriptError(
            "; ".join(message for _, message in sorted(diagnostics)), kind="validation"
        )
    return tree


def run_script(
    source: str, namespace: Mapping[str, Any], *, policy: ScriptPolicy | None = None
) -> Any:
    """Check, execute, and return the script's ``answer``.

    The caller supplies the whole ``namespace`` (`ctx` and the operators);
    a script cannot import, so what it can reach is decided entirely here.
    """
    active = policy or DEFAULT_POLICY
    tree = check(source, active, provided=namespace.keys())
    scope: dict[str, Any] = {
        "__builtins__": dict(SAFE_BUILTINS),
        **SAFE_BUILTINS,
        **dict(namespace),
    }
    with _step_budget(active.max_steps):
        try:
            exec(compile(tree, _FILENAME, "exec"), scope)  # noqa: S102
        except _BudgetExceeded as exc:
            raise ScriptError(str(exc), kind="budget") from exc
        except Exception as exc:  # noqa: BLE001 -- turn crashes into a handled error
            raise ScriptError(f"execution failed: {type(exc).__name__}: {exc}") from exc
    if RESULT_NAME not in scope:
        raise ScriptError(f"script did not produce `{RESULT_NAME}`")
    return scope[RESULT_NAME]

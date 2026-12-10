"""Actual indexed language context shared by understanding and script generation."""

from collections.abc import Sequence
from typing import Literal


def language_context(
    languages: Sequence[str],
    *,
    mode: Literal["understanding", "codegen"] = "understanding",
) -> str:
    """Keep legacy prompts identical when no language context was supplied."""
    names = tuple(sorted({name.strip().lower() for name in languages if name.strip()}))
    if not names:
        return ""
    result = "\nIndexed source languages: " + ", ".join(names) + ".\n"
    if mode == "codegen":
        # Read adapter declarations lazily; prompt generation must not load a
        # grammar or infer capabilities from the current graph's sparse rows.
        from codesense.lang import LANGUAGES

        for name in names:
            try:
                adapter = LANGUAGES.get(name)
            except KeyError:
                continue
            kinds = sorted({"file", *adapter.indexed_kinds})
            edges = sorted(getattr(adapter, "relation_kinds", ()))
            result += f"{name} element kinds: {', '.join(kinds)}.\n"
            result += f"{name} supported edges: {', '.join(edges)}.\n"
        result += (
            'kind="function" is exact and distinct from kind="method". '
            "Use callable for function/method/constructor together and type for types. "
            "module is not a legal kind: module sources are file elements. "
            "Hierarchy edges point from concrete to abstract; use backward to find subtypes "
            "or overriding methods.\n"
        )
    if "python" in names:
        if mode == "codegen":
            return result + (
                "Python function means module/nested functions; method means class methods. "
                "Annotation postings describe decorator uses, not type hints. "
                "Imports may point to module files or declarations.\n"
            )
        result += (
            "For Python, annotation postings describe decorator uses; "
            "type hints are not decorators. "
            "The annotation result target still means annotation_type, not decorator functions. "
            "Function targets include module/nested functions and methods; "
            "variable targets include "
            "module bindings and fields. Imports may point to module files or declarations.\n"
        )
    return result

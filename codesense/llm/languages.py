"""Actual indexed language context shared by understanding and script generation."""

from collections.abc import Sequence


def language_context(languages: Sequence[str]) -> str:
    """Keep legacy prompts identical when no language context was supplied."""
    names = tuple(sorted({name.strip().lower() for name in languages if name.strip()}))
    if not names:
        return ""
    result = "\nIndexed source languages: " + ", ".join(names) + ".\n"
    if "python" in names:
        result += (
            "For Python, annotation postings describe decorator uses; "
            "type hints are not decorators. "
            "The annotation result target still means annotation_type, not decorator functions. "
            "Function targets include module/nested functions and methods; "
            "variable targets include "
            "module bindings and fields. Imports may point to module files or declarations.\n"
        )
    return result

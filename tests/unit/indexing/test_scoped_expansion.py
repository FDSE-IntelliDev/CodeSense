"""Framework expansion adapters retain their language scopes."""

from __future__ import annotations

from codesense.indexing.expansion import build_expansion_table
from codesense.lang.java import JavaLanguage
from codesense.ql.store import Expansion


def test_single_adapter_scopes_framework_rules() -> None:
    table = build_expansion_table(
        language=JavaLanguage(), lexical={"mapping": [("map", 0.9, "prefix")]}
    )

    get_mapping = next(
        rule for rule in table.expand("@RequestMapping") if rule.target == "@GetMapping"
    )
    assert get_mapping.target_language == "java"
    assert get_mapping.score == 1.0
    assert table.expand("mapping") == (Expansion("map", 0.9, "prefix"),)


class _OtherFrameworkLanguage(JavaLanguage):
    name = "python"

    def expansions(self) -> dict[str, list[tuple[str, float, str]]]:
        return {"@RequestMapping": [("@GetMapping", 0.6, "framework")]}


def test_multiple_adapters_preserve_rules_with_the_same_target() -> None:
    table = build_expansion_table(languages=(JavaLanguage(), _OtherFrameworkLanguage()))

    assert {
        (rule.target_language, rule.score)
        for rule in table.expand("@RequestMapping")
        if rule.target == "@GetMapping"
    } == {("java", 1.0), ("python", 0.6)}

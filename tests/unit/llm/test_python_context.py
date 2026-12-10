"""Inject language facts into both model stages without making model requests."""

import json

import pytest

from codesense.llm.codegen import ScriptGenerator
from codesense.llm.compiler import QueryUnderstanding
from codesense.llm.config import LlmConfig
from codesense.llm.schema import TargetKind
from tests.unit.llm.test_compiler import valid_payload


def test_python_context_reaches_understanding_generation_and_repair(monkeypatch):
    prompts = []
    monkeypatch.setattr(
        QueryUnderstanding,
        "_ask",
        lambda self, prompt, **kwargs: (
            prompts.append(prompt) or {"content": json.dumps(valid_payload())}
        ),
    )
    monkeypatch.setattr(
        ScriptGenerator,
        "_ask",
        lambda self, prompt, **kwargs: prompts.append(prompt) or "answer = all_symbols(ctx)",
    )
    config = LlmConfig(api_key="test")
    assert QueryUnderstanding(config).understand("decorators", "demo", (), languages=("python",))
    generator = ScriptGenerator(config)
    generator.generate("decorators", "demo", symbols=2, edges=0, languages=("python",))
    generator.repair(
        "decorators", "demo", "bad", "error", symbols=2, edges=0, languages=("python",)
    )
    assert len(prompts) == 3
    assert all("python" in prompt and "decorator" in prompt for prompt in prompts)
    assert TargetKind("variable").value == "variable"


def test_codegen_python_context_distinguishes_function_and_method():
    from codesense.llm.languages import language_context

    context = language_context(("python",), mode="codegen")
    assert "Function targets include" not in context
    assert "callable" in context and "module is not" in context
    assert "function" in context and "method" in context
    assert "Function targets include" in language_context(("python",))


def test_python_codegen_prompt_keeps_overrides_and_omits_java_only_noise():
    from codesense.llm.codegen import _generation_prompt

    prompt = _generation_prompt(
        "find handlers", "demo", symbols=10, edges=2, judge_enabled=False, languages=("python",)
    )
    for edge in ("calls", "contains", "references", "imports", "in_file", "extends", "overrides"):
        assert edge in prompt
    for java_only in (
        "PageRequest",
        "implements",
        "interface",
        "record",
        "enum",
        "These lightweight Java relations",
    ):
        assert java_only not in prompt
    assert "cohere(" in prompt and "boost(" in prompt and "match(" in prompt


def test_java_and_legacy_empty_language_prompt_retain_java_hierarchy_edges():
    from codesense.llm.codegen import _generation_prompt

    for languages in ((), ("java",)):
        prompt = _generation_prompt(
            "find handlers", "demo", symbols=10, edges=2, judge_enabled=False, languages=languages
        )
        assert "implements" in prompt and "PageRequest" in prompt
        assert "interface" in prompt and "overrides" in prompt


@pytest.mark.parametrize(
    "raw,canonical",
    [
        ((" Java ",), ("java",)),
        (("java", "JAVA"), ("java",)),
        (("PyThOn ",), ("python",)),
        ((" JAVA", "PYTHON "), ("java", "python")),
        ((" ",), ()),
    ],
)
def test_codegen_normalizes_language_names_before_selecting_capabilities(raw, canonical):
    from codesense.llm.codegen import _generation_prompt

    args = {"symbols": 10, "edges": 2, "judge_enabled": False}
    assert _generation_prompt("find handlers", "demo", languages=raw, **args) == (
        _generation_prompt("find handlers", "demo", languages=canonical, **args)
    )

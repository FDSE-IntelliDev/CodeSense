"""Inject language facts into both model stages without making model requests."""

import json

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
        lambda self, prompt: prompts.append(prompt) or {"content": json.dumps(valid_payload())},
    )
    monkeypatch.setattr(
        ScriptGenerator,
        "_ask",
        lambda self, prompt: prompts.append(prompt) or "answer = all_symbols(ctx)",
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

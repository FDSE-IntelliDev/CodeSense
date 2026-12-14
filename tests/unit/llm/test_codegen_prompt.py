"""Prompt and safe namespace contracts for generated QL."""

from __future__ import annotations

import json

import pytest

from codesense.llm.codegen import OPERATOR_SPEC, PROMPT, REPAIR_PROMPT, ScriptGenerator
from codesense.llm.config import LlmConfig
from codesense.llm.schema import QueryUnderstandingResult
from codesense.ql import run_script
from codesense.ql.context import EvalContext
from codesense.ql.store import (
    InMemoryEdgeStore,
    InMemoryExpansionTable,
    InMemoryPostingIndex,
    InMemorySymbolStore,
)
from codesense.search import _namespace
from tests.unit.test_search import planned_understanding


def test_plain_codegen_prompt_is_unchanged_without_brief_or_probe():
    import hashlib

    from codesense.llm.codegen import _generation_prompt

    prompt = _generation_prompt(
        "Find cache consumers",
        "demo",
        symbols=1000,
        edges=300,
        judge_enabled=False,
        languages=("python",),
        brief=None,
        probe=None,
    )
    assert (
        hashlib.sha256(prompt.encode()).hexdigest()
        == "2c673c6453baf43ab82e473f2227171c60951fa39c90bba37644d74366019301"
    )
    # Prompt must not depend on downstream candidate_limit / rerank_pool_limit B.
    prompt_b50 = _generation_prompt(
        "Find cache consumers",
        "demo",
        symbols=1000,
        edges=300,
        judge_enabled=False,
        languages=("python",),
        brief=None,
        probe=None,
        candidate_limit=50,
    )
    assert prompt_b50 == prompt


@pytest.mark.parametrize("with_probe", [False, True])
def test_generation_and_repair_prompts_include_brief_and_probe_evidence(monkeypatch, with_probe):
    from codesense.llm.schema import RetrievalBrief
    from codesense.ql.probe import probe_brief
    from tests.unit.llm.test_brief import brief_payload
    from tests.unit.ql.test_probe import context, probe_input

    brief = RetrievalBrief.model_validate(brief_payload())
    probe = probe_brief(probe_input("cache"), context()) if with_probe else None
    prompts = []
    monkeypatch.setattr(
        ScriptGenerator,
        "_ask",
        lambda self, prompt, **kwargs: prompts.append(prompt) or "answer=Frag()",
    )
    generator = ScriptGenerator(LlmConfig(api_key="test"))
    generator.generate("find consumers", "demo", symbols=1000, edges=300, brief=brief, probe=probe)
    generator.repair(
        "find consumers",
        "demo",
        "answer=bad()",
        "missing ctx",
        symbols=1000,
        edges=300,
        brief=brief,
        probe=probe,
    )
    assert prompts[0] in prompts[1]
    for prompt in prompts:
        assert "Retrieval Brief" in prompt and '"role": "core"' in prompt
        assert "callers/consumers can be core" in prompt
        assert "missing edges do not imply" in prompt
        if probe:
            assert probe.render_for_prompt() in prompt


def test_operator_spec_clarifies_boost_cohere_and_file_filter_contracts(monkeypatch):
    prompts = []
    monkeypatch.setattr(
        ScriptGenerator, "_ask", lambda self, prompt, **kwargs: prompts.append(prompt)
    )
    ScriptGenerator(LlmConfig(api_key="test")).generate(
        "find cache handling", "demo", symbols=10, edges=5, languages=("python",)
    )
    prompt = " ".join(prompts[0].split())
    assert "boost and cohere only reweight existing candidates" in prompt
    assert "neither adds missing nodes" in prompt
    assert 'file=("pkg/a/*", "pkg/b/*")' in prompt
    assert "does not support |" in prompt
    assert "Do not turn component or feature topics into file path filters" in prompt


def test_codegen_prompt_teaches_broad_base_and_restrained_kind_filtering(monkeypatch):
    prompts = []
    monkeypatch.setattr(
        ScriptGenerator, "_ask", lambda self, prompt, **kwargs: prompts.append(prompt)
    )
    ScriptGenerator(LlmConfig(api_key="test")).generate(
        "find cache handling", "demo", symbols=10, edges=5
    )
    prompt = " ".join(prompts[0].split())
    assert "weighted match mapping or | union" in prompt
    assert "Do not default to only(kind=...)" in prompt
    assert 'only(candidates, kind=("callable", "type"))' in prompt
    assert '"cache": 1.0' in prompt
    assert "cohere(producer | consumer)" in prompt
    assert "project to the requested result endpoint" in prompt


def test_ultra_codegen_prompt_advises_union_for_coequal_units(monkeypatch):
    prompts = []
    monkeypatch.setattr(
        ScriptGenerator, "_ask", lambda self, prompt, **kwargs: prompts.append(prompt)
    )
    understood = planned_understanding()
    generator = ScriptGenerator(LlmConfig(api_key="test"))
    generator.generate("alloc", "demo", symbols=10, edges=5, understanding=understood)
    generator.repair(
        "alloc", "demo", "bad", "missing ctx", symbols=10, edges=5, understanding=understood
    )
    for prompt in prompts:
        assert "coequal core units without explicit relations" in prompt
        assert "combine them with | before boost" in prompt
        context, _ = json.JSONDecoder().raw_decode(prompt.split("```json\n", 1)[1])
        assert context == understood.model_dump(mode="json")


def test_plain_codegen_prompt_is_unchanged_with_optional_context(monkeypatch):
    prompts = []
    monkeypatch.setattr(
        ScriptGenerator, "_ask", lambda self, prompt, **kwargs: prompts.append(prompt)
    )
    generator = ScriptGenerator(LlmConfig(api_key="test"))
    generator.generate("alloc", "demo", symbols=1234, edges=20, understanding=None)
    generator.repair(
        "alloc", "demo", "bad", "missing ctx", symbols=1234, edges=20, understanding=None
    )
    expected = PROMPT.format(
        project="demo",
        query="alloc",
        spec=OPERATOR_SPEC,
        symbols="1,234",
        edges="20",
        judging="disabled",
        candidate_limit=20,
    )
    assert prompts == [
        expected,
        REPAIR_PROMPT.format(original_prompt=expected, script="bad", diagnostic="missing ctx"),
    ]


def test_understanding_is_json_context_in_generate_and_repair(monkeypatch):
    prompts = []
    monkeypatch.setattr(
        ScriptGenerator, "_ask", lambda self, prompt, **kwargs: prompts.append(prompt)
    )
    payload = planned_understanding(target="file").model_dump(mode="json")
    payload["units"][0]["concept"] = '分页 "请求"\n内容'
    payload["units"][0]["terms"] = [
        {
            "value": value,
            "source": source,
            "weight": weight,
            "related_query_terms": ["alloc"],
            "reason": "测试扩展",
        }
        for value, source, weight in [
            ("alloc", "literal", 1),
            ("allocate", "synonym", 0.9),
            ("pool", "derived", 0.8),
        ]
    ]
    payload["relations"] = [
        {
            "source": {"kind": "unit", "unit": "allocation"},
            "target": {"kind": "result", "unit": None},
            "edges": ["references"],
        }
    ]
    understanding = QueryUnderstandingResult.model_validate(payload)
    generator = ScriptGenerator(LlmConfig(api_key="test"))
    generator.generate(
        "original query",
        "demo",
        (("never_send_vocab", 999),),
        symbols=5,
        edges=6,
        understanding=understanding,
    )
    generator.repair(
        "original query",
        "demo",
        "bad",
        "missing ctx",
        symbols=5,
        edges=6,
        understanding=understanding,
    )
    for prompt in prompts:
        context, _ = json.JSONDecoder().raw_decode(prompt.split("```json\n", 1)[1])
        assert context == payload
        assert "Query: original query" in prompt and "never_send_vocab" not in prompt
        assert "advisory" in prompt and "original query" in prompt
        assert "answer = candidates" in prompt and "**write no imports**" in prompt
    assert "Diagnostic: missing ctx" in prompts[1] and "Previous script:" in prompts[1]


def test_codegen_generation_and_repair_guide_full_candidates_independent_of_budget(
    monkeypatch,
) -> None:
    prompts = []
    monkeypatch.setattr(
        ScriptGenerator, "_ask", lambda self, prompt, **kwargs: prompts.append(prompt)
    )
    generator = ScriptGenerator(LlmConfig(api_key="test"))
    generator.generate("alloc", "demo", symbols=30, edges=0, candidate_limit=35)
    generator.generate("alloc", "demo", symbols=30, edges=0, candidate_limit=80)
    generator.repair("alloc", "demo", "bad", "missing ctx", symbols=30, edges=0, candidate_limit=50)
    assert prompts[0] == prompts[1]
    for prompt in prompts:
        assert "answer = candidates" in prompt
        assert "Return the top 20" not in prompt
    assert "missing ctx" in prompts[2]


def test_codegen_prompt_documents_project_and_reference_edges() -> None:
    for term in ("project", "references", "imports", "in_file"):
        assert term in OPERATOR_SPEC
    assert "PageRequest" in OPERATOR_SPEC
    assert "The operator reference includes" not in PROMPT


def test_codegen_prompt_receives_the_runtime_judging_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts: list[str] = []
    monkeypatch.setattr(
        ScriptGenerator,
        "_ask",
        lambda self, prompt, **kwargs: prompts.append(prompt) or "answer = top(frag, 20)",
    )
    generator = ScriptGenerator(LlmConfig(api_key="test"))

    generator.generate(
        "find allocators",
        "demo",
        (("alloc", 2),),
        symbols=10,
        edges=20,
        judge_enabled=True,
    )

    assert "Semantic judging: enabled" in prompts[0]
    assert "When judging is enabled" in prompts[0]


def test_codegen_prompt_does_not_receive_the_project_vocabulary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts: list[str] = []
    monkeypatch.setattr(
        ScriptGenerator,
        "_ask",
        lambda self, prompt, **kwargs: prompts.append(prompt) or "answer = top(frag, 20)",
    )

    ScriptGenerator(LlmConfig(api_key="test")).generate(
        "find allocators",
        "demo",
        (("never_send_project_vocab", 999),),
        symbols=10,
        edges=20,
    )

    assert "never_send_project_vocab" not in prompts[0]
    assert "vocabulary of this codebase" not in prompts[0]


def test_codegen_prompt_documents_hierarchy_relations_and_direction() -> None:
    spec = OPERATOR_SPEC.lower()

    assert all(edge in spec for edge in ("extends", "implements", "overrides"))
    assert "concrete" in spec
    assert "abstract" in spec
    assert "confidence" in spec


def test_codegen_prompt_documents_contains_direction_and_container_kinds() -> None:
    spec = " ".join(OPERATOR_SPEC.lower().split())

    assert "container to its direct member" in spec
    assert "forward projection from a type finds its members" in spec
    assert "backward projection from a member finds its owning type" in spec
    assert 'backward over `contains` with `kind="method"`' in spec
    for kind in ("class", "interface", "record", "enum"):
        assert kind in spec


def test_codegen_prompt_protects_non_empty_anchor_from_empty_intersections() -> None:
    spec = " ".join(OPERATOR_SPEC.lower().split())

    assert "primary anchor" in spec
    assert "never intersect a non-empty fragment with an empty fragment" in spec
    assert "fall back to the primary anchor" in spec


def test_repair_prompt_includes_script_and_compact_diagnostic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts: list[str] = []
    monkeypatch.setattr(
        ScriptGenerator,
        "_ask",
        lambda self, prompt, **kwargs: (
            prompts.append(prompt) or "```python\nanswer = eval_unit(unit, ctx)\n```"
        ),
    )

    repaired = ScriptGenerator(LlmConfig(api_key="test")).repair(
        "find allocators",
        "demo",
        "answer = eval_unit(unit)",
        "line 1: eval_unit() missing a required argument: 'ctx'",
        symbols=10,
        edges=20,
    )

    assert repaired == "answer = eval_unit(unit, ctx)"
    assert "answer = eval_unit(unit)" in prompts[0]
    assert "line 1: eval_unit()" in prompts[0]
    assert "eval_unit(unit, ctx)" in prompts[0]


def test_project_is_available_to_safe_generated_scripts() -> None:
    ctx = EvalContext(
        symbols=InMemorySymbolStore(()),
        postings=InMemoryPostingIndex({}, total_symbols=0),
        expansion=InMemoryExpansionTable({}),
        edges=InMemoryEdgeStore(()),
    )
    script = (
        'unit = QueryUnit("q", satisfiers=(LexicalSatisfier(terms=(Term("x"),)),))\n'
        "answer = project(eval_unit(unit, ctx), ctx)"
    )

    # The script validator derives top-level call permissions from this one
    # injected namespace; no parallel whitelist should be necessary.
    result = run_script(script, _namespace(ctx))

    assert result.nodes == {}


def test_operator_spec_documents_match_and_exact_constructor_signatures():
    from codesense.llm.codegen import OPERATOR_SPEC

    assert "match(terms" in OPERATOR_SPEC
    assert 'Term(value, source="literal", weight=1.0' in OPERATOR_SPEC
    assert "AnnotationSatisfier(units=" in OPERATOR_SPEC
    assert "ModifierSatisfier(modifiers=" in OPERATOR_SPEC
    assert "no exact=" in OPERATOR_SPEC


def test_codegen_prompt_guards_generic_verbs_and_independent_core_subjects(monkeypatch):
    from codesense.llm.schema import RetrievalBrief
    from tests.unit.llm.test_brief import brief_payload

    prompts: list[str] = []
    monkeypatch.setattr(
        ScriptGenerator, "_ask", lambda self, prompt, **kwargs: prompts.append(prompt)
    )
    brief = RetrievalBrief.model_validate(brief_payload())
    ScriptGenerator(LlmConfig(api_key="test")).generate(
        "find callers", "demo", symbols=10, edges=5, brief=brief
    )
    prompt = " ".join(prompts[0].split())
    assert "use generic action verbs" in prompt
    assert "auxiliary scoring signals" in prompt
    assert "Explicit code identifiers or the sole concept asked by the query are exempt" in prompt
    assert "never place an independent returned subject solely inside a boost branch" in prompt
    assert "only when the query asks for the callee's own code as well" in prompt
    assert "boost(base, reach(context," not in prompt

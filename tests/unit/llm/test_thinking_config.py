"""Stage-specific request flags are explicit, validated and provider-optional."""

import json

import pytest

from codesense.llm import INHERIT_THINKING, LlmConfig, validate_enable_thinking

STAGES = ("brief", "codegen", "compiler", "judge", "rerank")


def test_llm_config_defaults_omit_enable_thinking_for_all_stages():
    config = LlmConfig(api_key="test")
    assert all(config.thinking_payload(stage) == {} for stage in STAGES)


def test_llm_config_per_stage_isolation():
    config = LlmConfig(api_key="test", rerank_enable_thinking=False)
    assert config.thinking_payload("rerank") == {"enable_thinking": False}
    assert all(config.thinking_payload(stage) == {} for stage in STAGES[:-1])


def test_thinking_payload_distinguishes_inherit_from_explicit_none():
    config = LlmConfig(api_key="test", rerank_enable_thinking=False)
    assert config.thinking_payload("rerank", INHERIT_THINKING) == {"enable_thinking": False}
    assert config.thinking_payload("rerank", None) == {}
    assert config.thinking_payload("rerank", True) == {"enable_thinking": True}


@pytest.mark.parametrize("bad", ["false", "true", 0, 1, []])
def test_validate_enable_thinking_rejects_non_bool_values(bad):
    for stage in STAGES:
        with pytest.raises(ValueError):
            LlmConfig(api_key="test", **{f"{stage}_enable_thinking": bad})
    with pytest.raises(ValueError):
        LlmConfig(api_key="test").thinking_payload("rerank", bad)
    with pytest.raises(ValueError):
        validate_enable_thinking(bad)


def test_enable_thinking_for_rejects_unknown_stage():
    config = LlmConfig(api_key="test")
    with pytest.raises(ValueError):
        config.enable_thinking_for("missing")
    with pytest.raises(ValueError):
        config.thinking_payload("missing", None)


def test_llm_config_repr_still_hides_api_key():
    assert "private-test-value" not in repr(LlmConfig(api_key="private-test-value"))


def clients():
    from codesense.llm import (
        OpenAICompatibleJudge,
        QueryUnderstanding,
        RetrievalBriefExtractor,
        ScriptGenerator,
        SnippetReranker,
    )

    return dict(
        zip(
            STAGES,
            (
                RetrievalBriefExtractor,
                ScriptGenerator,
                QueryUnderstanding,
                OpenAICompatibleJudge,
                SnippetReranker,
            ),
            strict=True,
        )
    )


class RequestSession:
    def __init__(self, *contents):
        self.contents = iter(contents or ("{}",))
        self.requests = []

    def post(self, url, **kwargs):
        self.requests.append(kwargs["json"])
        content = next(self.contents)

        class Response:
            def raise_for_status(self):
                pass

            def json(self):
                return {
                    "choices": [{"message": {"content": content}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                }

        return Response()


def test_all_five_clients_omit_enable_thinking_when_config_is_none():
    for client in clients().values():
        session = RequestSession()
        client(LlmConfig(api_key="test"), session=session)._ask("q")
        assert "enable_thinking" not in session.requests[0]


@pytest.mark.parametrize("chosen", STAGES)
def test_all_five_clients_read_only_their_own_config_stage(chosen):
    config = LlmConfig(api_key="test", **{f"{chosen}_enable_thinking": False})
    for stage, client in clients().items():
        session = RequestSession()
        client(config, session=session)._ask("q")
        if stage == chosen:
            assert session.requests[0]["enable_thinking"] is False
        else:
            assert "enable_thinking" not in session.requests[0]


@pytest.mark.parametrize("override", [None, True, False])
def test_all_five_clients_support_constructor_override_including_explicit_none(override):
    config = LlmConfig(api_key="test", **{f"{s}_enable_thinking": True for s in STAGES})
    for client in clients().values():
        session = RequestSession()
        client(config, session=session, enable_thinking=override)._ask("q")
        if override is None:
            assert "enable_thinking" not in session.requests[0]
        else:
            assert session.requests[0]["enable_thinking"] is override


@pytest.mark.parametrize("bad", ["false", 0, 1, []])
def test_all_five_clients_reject_invalid_constructor_enable_thinking(bad):
    for client in clients().values():
        with pytest.raises(ValueError):
            client(LlmConfig(api_key="test"), enable_thinking=bad)


def test_repair_calls_inherit_stage_enable_thinking():
    from tests.unit.llm.test_brief import brief_payload
    from tests.unit.llm.test_compiler import valid_payload

    for stage, payload, method in (
        ("brief", brief_payload(), "extract"),
        ("compiler", valid_payload(), "understand"),
    ):
        session = RequestSession("{}", json.dumps(payload))
        client = clients()[stage](
            LlmConfig(api_key="test", **{f"{stage}_enable_thinking": False}), session=session
        )
        assert getattr(client, method)("q", "p", ()) is not None
        assert len(session.requests) == 2
        assert all(request["enable_thinking"] is False for request in session.requests)
    session = RequestSession("answer = match('x')")
    client = clients()["codegen"](
        LlmConfig(api_key="test", codegen_enable_thinking=False), session=session
    )
    assert client.repair("q", "p", "answer = None", "bad output", symbols=10, edges=2)
    assert session.requests[0]["enable_thinking"] is False

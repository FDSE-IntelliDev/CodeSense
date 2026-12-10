from types import SimpleNamespace

import pytest
import requests

from evaluation.query_mining import OpenAIQueryGenerator


class _Response:
    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict[str, object]:
        return {"choices": [{"message": {"content": "Find buffer backpressure code"}}]}


class _Session:
    def __init__(self, response: object) -> None:
        self.response = response
        self.calls: list[dict[str, object]] = []

    def post(self, url: str, **kwargs: object) -> object:
        self.calls.append({"url": url, **kwargs})
        return self.response


def test_openai_query_generator_sends_configured_model_and_prompt() -> None:
    config = SimpleNamespace(
        api_key="secret",
        base_url="https://llm.example/v1",
        model="qwen-plus",
        timeout=12.0,
    )
    session = _Session(_Response())

    answer = OpenAIQueryGenerator(config, session=session).generate("make a query")

    assert answer == "Find buffer backpressure code"
    assert session.calls == [
        {
            "url": "https://llm.example/v1/chat/completions",
            "headers": {"Authorization": "Bearer secret"},
            "json": {
                "model": "qwen-plus",
                "messages": [{"role": "user", "content": "make a query"}],
                "temperature": 0,
            },
            "timeout": 12.0,
        }
    ]


class _FailingSession:
    def post(self, *args: object, **kwargs: object) -> object:
        raise RuntimeError("request failed")


def test_openai_query_generator_degrades_on_request_failure() -> None:
    config = SimpleNamespace(
        api_key="secret",
        base_url="https://llm.example/v1",
        model="qwen-plus",
        timeout=12.0,
    )

    assert OpenAIQueryGenerator(config, session=_FailingSession()).generate("make a query") is None


class _SequenceSession:
    def __init__(self, outcomes):
        self.outcomes = iter(outcomes)
        self.count = 0

    def post(self, *args, **kwargs):
        self.count += 1
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _http_response(status):
    response = requests.Response()
    response.status_code = status
    return response


def _config():
    return SimpleNamespace(
        api_key="fixture", base_url="https://llm.example/v1", model="fixture", timeout=1
    )


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_openai_query_generator_retries_transient_http_and_request_errors(status):
    session = _SequenceSession([_http_response(status), requests.Timeout(), _Response()])
    sleeps = []
    result = OpenAIQueryGenerator(
        _config(), session=session, max_retries=3, retry_backoff=1, sleep=sleeps.append
    ).generate("query")
    assert result == "Find buffer backpressure code"
    assert session.count == 3 and sleeps == [1, 2]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_openai_query_generator_does_not_retry_client_400_error(status):
    session = _SequenceSession([_http_response(status)])
    sleeps = []
    assert (
        OpenAIQueryGenerator(_config(), session=session, sleep=sleeps.append).generate("query")
        is None
    )
    assert session.count == 1 and not sleeps


def test_openai_query_generator_returns_none_after_retries_exhausted():
    session = _SequenceSession([_http_response(503) for _ in range(4)])
    sleeps = []
    assert (
        OpenAIQueryGenerator(
            _config(), session=session, max_retries=3, sleep=sleeps.append
        ).generate("query")
        is None
    )
    assert session.count == 4 and sleeps == [1, 2, 4]


def test_generator_does_not_log_exception_contents(capsys):
    session = _SequenceSession([RuntimeError("SECRET_REQUEST_HEADERS")])
    assert OpenAIQueryGenerator(_config(), session=session, max_retries=0).generate("query") is None
    assert not capsys.readouterr().out

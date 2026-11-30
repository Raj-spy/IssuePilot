import asyncio
from types import SimpleNamespace

import httpx
import pytest
from groq import BadRequestError, RateLimitError

from issuepilot.config import Settings
from issuepilot.llm import LLM, LLMOutputError, LLMRateLimitError, TokenPerMinuteLimiter
from issuepilot.schemas import FileSelection


class FakeCompletions:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        message = SimpleNamespace(content=outcome)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def make_llm(outcomes, *, tokens_per_minute=20000):
    settings = Settings(
        _env_file=None,
        groq_api_key="not-used",
        llm_tokens_per_minute=tokens_per_minute,
    )
    instance = LLM.__new__(LLM)
    instance.client = SimpleNamespace(
        chat=SimpleNamespace(completions=FakeCompletions(outcomes))
    )
    instance.model = settings.model
    instance.reasoning_effort = settings.reasoning_effort
    instance.json_max_tokens = settings.json_max_tokens
    instance.sem = asyncio.Semaphore(2)
    instance.token_limiter = TokenPerMinuteLimiter(tokens_per_minute)
    return instance


def rate_limit_error(retry_after="0"):
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    response = httpx.Response(429, headers={"Retry-After": retry_after}, request=request)
    return RateLimitError("rate limited", response=response, body=None)


def tool_use_error():
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    body = {
        "error": {
            "message": "Tool choice is none, but model called a tool",
            "code": "tool_use_failed",
        }
    }
    response = httpx.Response(400, json=body, request=request)
    return BadRequestError("tool call rejected", response=response, body=body)


def bad_request_error():
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    body = {"error": {"message": "Invalid request", "code": "invalid_request_error"}}
    response = httpx.Response(400, json=body, request=request)
    return BadRequestError("invalid request", response=response, body=body)


async def no_sleep(_seconds):
    return None


def test_json_retries_empty_content_and_uses_minimum_token_budget(monkeypatch):
    monkeypatch.setattr("issuepilot.llm.asyncio.sleep", no_sleep)
    llm = make_llm(["", '{"files":["src/app.py"]}'])

    result = asyncio.run(llm.json("Choose files", "issue", schema=FileSelection, max_tokens=200))

    assert result == {"files": ["src/app.py"]}
    assert len(llm.client.chat.completions.calls) == 2
    assert all(call["max_tokens"] >= 1500 for call in llm.client.chat.completions.calls)
    assert "previous response" in llm.client.chat.completions.calls[1]["messages"][0]["content"].lower()


def test_json_retries_schema_validation_error_and_malformed_json(monkeypatch):
    monkeypatch.setattr("issuepilot.llm.asyncio.sleep", no_sleep)
    llm = make_llm(['{"files":[]}', "not json", '{"files":["internal/stackql/file.go"]}'])

    result = asyncio.run(llm.json("Choose files", "issue", schema=FileSelection))

    assert result == {"files": ["internal/stackql/file.go"]}
    assert len(llm.client.chat.completions.calls) == 3


def test_json_accepts_fenced_json(monkeypatch):
    monkeypatch.setattr("issuepilot.llm.asyncio.sleep", no_sleep)
    llm = make_llm(['```json\n{"files":["src/app.py"]}\n```'])

    assert asyncio.run(llm.json("Choose files", "issue", schema=FileSelection)) == {
        "files": ["src/app.py"]
    }


def test_reasoning_effort_is_only_sent_to_supported_models():
    llm = make_llm(['{"files":["src/app.py"]}', '{"files":["src/app.py"]}'])

    asyncio.run(llm.json("Choose files", "issue", schema=FileSelection))
    asyncio.run(llm.json("Choose files", "issue", schema=FileSelection, model="openai/gpt-oss-20b"))

    ordinary_call, reasoning_call = llm.client.chat.completions.calls
    assert "reasoning_effort" not in ordinary_call
    assert reasoning_call["reasoning_effort"] == "low"


def test_rate_limit_retries_then_succeeds(monkeypatch):
    monkeypatch.setattr("issuepilot.llm.asyncio.sleep", no_sleep)
    llm = make_llm([rate_limit_error(), '{"files":["src/app.py"]}'])

    assert asyncio.run(llm.json("Choose files", "issue", schema=FileSelection)) == {
        "files": ["src/app.py"]
    }
    assert len(llm.client.chat.completions.calls) == 2


def test_persistent_rate_limit_raises_typed_error(monkeypatch):
    monkeypatch.setattr("issuepilot.llm.asyncio.sleep", no_sleep)
    llm = make_llm([rate_limit_error()] * 3)

    with pytest.raises(LLMRateLimitError, match="rate limit persisted"):
        asyncio.run(llm.json("Choose files", "issue", schema=FileSelection))
    assert len(llm.client.chat.completions.calls) == 3


def test_repeated_invalid_output_raises_typed_error_not_validation_traceback(monkeypatch):
    monkeypatch.setattr("issuepilot.llm.asyncio.sleep", no_sleep)
    llm = make_llm(["", '{"files":[]}', "still not json"])

    with pytest.raises(LLMOutputError, match="after 3 attempts"):
        asyncio.run(llm.json("Choose files", "issue", schema=FileSelection))


def test_tool_use_bad_request_retries_as_invalid_model_output(monkeypatch):
    monkeypatch.setattr("issuepilot.llm.asyncio.sleep", no_sleep)
    llm = make_llm([tool_use_error(), '{"files":["src/app.py"]}'])

    result = asyncio.run(llm.json("Choose files", "issue", schema=FileSelection))

    assert result == {"files": ["src/app.py"]}
    assert len(llm.client.chat.completions.calls) == 2
    retry_system = llm.client.chat.completions.calls[1]["messages"][0]["content"].lower()
    assert "do not call tools" in retry_system


def test_repeated_tool_use_bad_request_raises_typed_output_error(monkeypatch):
    monkeypatch.setattr("issuepilot.llm.asyncio.sleep", no_sleep)
    llm = make_llm([tool_use_error()] * 3)

    with pytest.raises(LLMOutputError, match="tool call instead of returning JSON"):
        asyncio.run(llm.json("Choose files", "issue", schema=FileSelection))


def test_unrelated_bad_request_is_not_converted_to_invalid_model_output(monkeypatch):
    monkeypatch.setattr("issuepilot.llm.asyncio.sleep", no_sleep)
    llm = make_llm([bad_request_error()])

    with pytest.raises(BadRequestError, match="invalid request"):
        asyncio.run(llm.json("Choose files", "issue", schema=FileSelection))

    assert len(llm.client.chat.completions.calls) == 1

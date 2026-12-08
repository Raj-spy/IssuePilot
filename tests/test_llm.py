import asyncio
from types import SimpleNamespace

import pytest
from google.genai.errors import APIError

from issuepilot.config import Settings
from issuepilot.llm import LLM, LLMOutputError, LLMRateLimitError, TokenPerMinuteLimiter
from issuepilot.schemas import FileSelection


class FakeModels:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    async def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(text=outcome)


def make_llm(outcomes, *, tokens_per_minute=20000):
    settings = Settings(
        _env_file=None,
        gemini_api_key="not-used",
        llm_tokens_per_minute=tokens_per_minute,
    )
    instance = LLM.__new__(LLM)
    instance.models = FakeModels(outcomes)
    instance.client = SimpleNamespace(models=instance.models)
    instance.model = settings.model
    instance.json_max_tokens = settings.json_max_tokens
    instance.sem = asyncio.Semaphore(2)
    instance.token_limiter = TokenPerMinuteLimiter(tokens_per_minute)
    return instance


def rate_limit_error():
    return APIError(
        429,
        {"error": {"message": "rate limited", "status": "RESOURCE_EXHAUSTED"}},
    )


def bad_request_error():
    return APIError(
        400,
        {"error": {"message": "Invalid request", "status": "INVALID_ARGUMENT"}},
    )


async def no_sleep(_seconds):
    return None


def test_settings_read_gemini_environment(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "not-a-real-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-test-model")

    settings = Settings(_env_file=None)

    assert settings.gemini_api_key == "not-a-real-key"
    assert settings.model == "gemini-test-model"


def test_invalid_gemini_model_is_rejected_without_echoing_value():
    misplaced_key = "not-a-gemini-model-secret-value"
    settings = Settings(
        _env_file=None,
        github_token="not-used",
        gemini_api_key="not-used",
        model=misplaced_key,
    )

    with pytest.raises(SystemExit) as error:
        settings.validate_settings()

    assert "GEMINI_MODEL" in str(error.value)
    assert misplaced_key not in str(error.value)


def test_gemini_client_can_be_created_and_closed():
    settings = Settings(_env_file=None, gemini_api_key="not-a-real-key")

    async def create_and_close():
        llm = LLM(settings)
        assert llm.model == settings.model
        await llm.close()

    asyncio.run(create_and_close())


def test_json_retries_empty_content_and_uses_configured_token_budget(monkeypatch):
    monkeypatch.setattr("issuepilot.llm.asyncio.sleep", no_sleep)
    llm = make_llm(["", '{"files":["src/app.py"]}'])

    result = asyncio.run(llm.json("Choose files", "issue", schema=FileSelection, max_tokens=200))

    assert result == {"files": ["src/app.py"]}
    calls = llm.models.calls
    assert len(calls) == 2
    assert all(call["config"].max_output_tokens == 2000 for call in calls)
    assert calls[0]["config"].response_mime_type == "application/json"
    assert "previous response" in calls[1]["config"].system_instruction.lower()


def test_json_retries_schema_validation_error_and_malformed_json(monkeypatch):
    monkeypatch.setattr("issuepilot.llm.asyncio.sleep", no_sleep)
    llm = make_llm(['{"files":[]}', "not json", '{"files":["internal/stackql/file.go"]}'])

    result = asyncio.run(llm.json("Choose files", "issue", schema=FileSelection))

    assert result == {"files": ["internal/stackql/file.go"]}
    assert len(llm.models.calls) == 3


def test_json_accepts_fenced_json():
    llm = make_llm(['```json\n{"files":["src/app.py"]}\n```'])

    assert asyncio.run(llm.json("Choose files", "issue", schema=FileSelection)) == {
        "files": ["src/app.py"]
    }


def test_model_override_and_system_instruction_are_sent_to_gemini():
    llm = make_llm(['{"files":["src/app.py"]}'])

    asyncio.run(
        llm.json(
            "Choose files",
            "issue",
            schema=FileSelection,
            model="gemini-review-model",
        )
    )

    call = llm.models.calls[0]
    assert call["model"] == "gemini-review-model"
    assert call["config"].system_instruction.startswith("Choose files")


def test_rate_limit_retries_then_succeeds(monkeypatch):
    monkeypatch.setattr("issuepilot.llm.asyncio.sleep", no_sleep)
    llm = make_llm([rate_limit_error(), '{"files":["src/app.py"]}'])

    assert asyncio.run(llm.json("Choose files", "issue", schema=FileSelection)) == {
        "files": ["src/app.py"]
    }
    assert len(llm.models.calls) == 2


def test_persistent_rate_limit_raises_typed_error(monkeypatch):
    monkeypatch.setattr("issuepilot.llm.asyncio.sleep", no_sleep)
    llm = make_llm([rate_limit_error()] * 3)

    with pytest.raises(LLMRateLimitError, match="Gemini rate limit persisted"):
        asyncio.run(llm.json("Choose files", "issue", schema=FileSelection))
    assert len(llm.models.calls) == 3


def test_repeated_invalid_output_raises_typed_error_not_validation_traceback(monkeypatch):
    monkeypatch.setattr("issuepilot.llm.asyncio.sleep", no_sleep)
    llm = make_llm(["", '{"files":[]}', "still not json", "still not json"])

    with pytest.raises(LLMOutputError, match="after 4 attempts"):
        asyncio.run(llm.json("Choose files", "issue", schema=FileSelection))


def test_unrelated_api_error_is_not_retried():
    llm = make_llm([bad_request_error()])

    with pytest.raises(APIError, match="Invalid request"):
        asyncio.run(llm.chat("system", "user"))

    assert len(llm.models.calls) == 1

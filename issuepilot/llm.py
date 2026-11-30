"""Groq client wrapper with bounded retries, structured output validation, and token pacing."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from collections import deque
from email.utils import parsedate_to_datetime
from typing import Any, Literal, NotRequired, TypedDict, TypeVar

from groq import APIStatusError, AsyncGroq, RateLimitError
from pydantic import BaseModel, ValidationError

from .config import Settings

log = logging.getLogger("llm")

T = TypeVar("T", bound=BaseModel)


class ReasoningOptions(TypedDict):
    reasoning_effort: NotRequired[Literal["low", "medium", "high"]]


class LLMOutputError(Exception):
    """Raised when the model repeatedly returns empty or invalid structured output."""


class LLMRateLimitError(Exception):
    """Raised after retrying a provider rate limit without success."""


class TokenPerMinuteLimiter:
    """A shared rolling-window token budget for calls made by one LLM client."""

    def __init__(self, tokens_per_minute: int, window_seconds: float = 60.0):
        self.tokens_per_minute = tokens_per_minute
        self.window_seconds = window_seconds
        self._events: deque[tuple[float, int]] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self, tokens: int) -> None:
        if tokens > self.tokens_per_minute:
            raise ValueError(
                f"request estimate ({tokens} tokens) exceeds the per-minute budget "
                f"({self.tokens_per_minute})"
            )
        while True:
            async with self._lock:
                now = time.monotonic()
                cutoff = now - self.window_seconds
                while self._events and self._events[0][0] <= cutoff:
                    self._events.popleft()
                used = sum(count for _, count in self._events)
                if used + tokens <= self.tokens_per_minute:
                    self._events.append((now, tokens))
                    return
                wait_seconds = max(0.01, self.window_seconds - (now - self._events[0][0]))
            await asyncio.sleep(wait_seconds)


class LLM:
    """Thin Groq wrapper with shared rate limiting and strict JSON output handling."""

    JSON_ATTEMPTS = 4
    RATE_LIMIT_ATTEMPTS = 3
    REQUEST_TIMEOUT_SECONDS = 60.0

    def __init__(self, s: Settings, concurrency: int = 4):
        self.client = AsyncGroq(api_key=s.groq_api_key, timeout=self.REQUEST_TIMEOUT_SECONDS)
        self.model = s.model
        self.reasoning_effort = s.reasoning_effort
        self.json_max_tokens = s.json_max_tokens
        self.sem = asyncio.Semaphore(concurrency)
        self.token_limiter = TokenPerMinuteLimiter(s.llm_tokens_per_minute)

    async def chat(
        self,
        system: str,
        user: str,
        *,
        json_mode: bool = False,
        temperature: float = 0.2,
        max_tokens: int = 2048,
        model: str | None = None,
    ) -> str:
        selected_model = model or self.model
        supports_reasoning_effort = selected_model.startswith("openai/gpt-oss")
        requested_tokens = max_tokens + (2000 if supports_reasoning_effort else 0)
        estimated_prompt_tokens = (len(system) + len(user) + 3) // 4
        reservation = estimated_prompt_tokens + requested_tokens
        reasoning_options: ReasoningOptions = {}
        if supports_reasoning_effort:
            reasoning_options["reasoning_effort"] = self.reasoning_effort
        last_rate_limit: APIStatusError | None = None

        # Only send response_format when JSON mode is on (don't send None).
        extra: dict[str, Any] = {}
        if json_mode:
            extra["response_format"] = {"type": "json_object"}

        for attempt in range(self.RATE_LIMIT_ATTEMPTS):
            await self.token_limiter.acquire(reservation)
            try:
                async with self.sem:
                    response = await self.client.chat.completions.create(
                        model=selected_model,
                        temperature=temperature,
                        max_tokens=requested_tokens,
                        messages=[
                            {"role": "system", "content": system},
                            {"role": "user", "content": user},
                        ],
                        timeout=self.REQUEST_TIMEOUT_SECONDS,
                        **extra,
                        **reasoning_options,
                    )
                return response.choices[0].message.content or ""
            except RateLimitError as exc:
                last_rate_limit = exc
            except APIStatusError as exc:
                if exc.status_code != 429:
                    raise
                last_rate_limit = exc

            if attempt + 1 < self.RATE_LIMIT_ATTEMPTS:
                delay = _retry_delay(last_rate_limit, attempt)
                log.warning("Groq rate limited; retrying in %.2fs", delay)
                await asyncio.sleep(delay)

        raise LLMRateLimitError(
            f"Groq rate limit persisted after {self.RATE_LIMIT_ATTEMPTS} attempts"
        ) from last_rate_limit

    async def json(
        self,
        system: str,
        user: str,
        *,
        schema: type[T],
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float = 0.2,
    ) -> dict:
        output_budget = max(self.json_max_tokens, max_tokens or self.json_max_tokens)
        schema_instruction = json.dumps(schema.model_json_schema(), separators=(",", ":"))
        prompt_system = (
            f"{system}\nDo not call any tools or functions. "
            f"Respond with exactly one JSON object matching this JSON schema: "
            f"{schema_instruction}"
        )
        last_error = "empty model response"

        for attempt in range(self.JSON_ATTEMPTS):
            corrective_instruction = ""
            if attempt:
                corrective_instruction = (
                    f"\nThe previous response was invalid: {last_error}. "
                    "Do not call tools. Return a complete valid JSON object matching the schema exactly."
                )
            # Last two attempts: JSON mode off, we parse the JSON out of plain text.
            use_json_mode = attempt < self.JSON_ATTEMPTS - 2
            try:
                raw = await self.chat(
                    prompt_system + corrective_instruction,
                    user,
                    json_mode=use_json_mode,
                    model=model,
                    max_tokens=output_budget,
                    temperature=temperature if attempt == 0 else min(0.5, temperature + 0.15 * attempt),
                )
            except APIStatusError as exc:
                if not _is_retryable_400(exc):
                    raise
                last_error = (
                    "model attempted a tool call instead of returning JSON"
                    if "tool_use_failed" in str(exc).casefold()
                    else "model returned empty or invalid JSON"
                )
                log.warning("LLM 400 (%s); retry %d/%d", last_error, attempt + 1, self.JSON_ATTEMPTS)
                await asyncio.sleep(1.0)
                continue
            try:
                if not raw.strip():
                    raise ValueError("model returned empty content")
                validated = schema.model_validate(parse_json(raw))
                return validated.model_dump()
            except (json.JSONDecodeError, ValidationError, ValueError, TypeError) as exc:
                last_error = str(exc)[:800] or type(exc).__name__

        raise LLMOutputError(
            f"LLM returned invalid structured output after {self.JSON_ATTEMPTS} attempts: {last_error}"
        )


def _is_retryable_400(error: APIStatusError) -> bool:
    """400s we can safely retry: the model called a tool, or Groq's JSON validation failed."""
    if error.status_code != 400:
        return False
    body = error.body
    if isinstance(body, dict):
        detail = body.get("error")
        if isinstance(detail, dict) and detail.get("code") in {
            "tool_use_failed",
            "json_validate_failed",
        }:
            return True
    text = str(error).casefold()
    return "tool_use_failed" in text or "json_validate_failed" in text


def _retry_delay(error: APIStatusError | None, attempt: int) -> float:
    headers = error.response.headers if error is not None else {}
    retry_after = headers.get("retry-after")
    exponential_backoff = min(60.0, 2.0**attempt)
    if retry_after:
        try:
            server_delay = max(0.0, float(retry_after))
            return max(server_delay, exponential_backoff) + random.uniform(0.0, 0.5)
        except ValueError:
            try:
                retry_time = parsedate_to_datetime(retry_after).timestamp()
                server_delay = max(0.0, retry_time - time.time())
                return max(server_delay, exponential_backoff) + random.uniform(0.0, 0.5)
            except (TypeError, ValueError, OverflowError):
                log.warning("Ignoring malformed Retry-After header")
    return exponential_backoff + random.uniform(0.0, 0.5)


def parse_json(raw: str) -> dict:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"\A```(?:json)?\s*", "", text, count=1, flags=re.IGNORECASE)
        text = re.sub(r"\s*```\Z", "", text, count=1).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise
        parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise TypeError("model response must be a JSON object")
    return parsed
"""Gemini client wrapper with bounded retries, structured output validation, and token pacing."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from collections import deque
from email.utils import parsedate_to_datetime
from typing import Any, TypeVar

from google import genai
from google.genai import types
from google.genai.errors import APIError
from pydantic import BaseModel, ValidationError

from .config import Settings

log = logging.getLogger("llm")

T = TypeVar("T", bound=BaseModel)


class LLMOutputError(Exception):
    """Raised when the model repeatedly returns empty or invalid structured output."""


class LLMRateLimitError(Exception):
    """Raised after retrying a Gemini rate limit without success."""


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
    """Thin Gemini wrapper with shared rate limiting and strict JSON output handling."""

    JSON_ATTEMPTS = 4
    RATE_LIMIT_ATTEMPTS = 3
    REQUEST_TIMEOUT_SECONDS = 60

    def __init__(self, s: Settings, concurrency: int = 4):
        client = genai.Client(
            api_key=s.gemini_api_key,
            http_options=types.HttpOptions(timeout=self.REQUEST_TIMEOUT_SECONDS * 1000),
        )
        self.client = client.aio
        self.model = s.model
        self.json_max_tokens = s.json_max_tokens
        self.sem = asyncio.Semaphore(concurrency)
        self.token_limiter = TokenPerMinuteLimiter(s.llm_tokens_per_minute)

    async def close(self) -> None:
        await self.client.aclose()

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
        estimated_prompt_tokens = (len(system) + len(user) + 3) // 4
        config_values: dict[str, Any] = {
            "system_instruction": system,
            "temperature": temperature,
            "max_output_tokens": max_tokens,
        }
        if json_mode:
            config_values["response_mime_type"] = "application/json"
        config = types.GenerateContentConfig(**config_values)
        last_rate_limit: APIError | None = None

        for attempt in range(self.RATE_LIMIT_ATTEMPTS):
            reservation = estimated_prompt_tokens + max_tokens
            await self.token_limiter.acquire(reservation)
            try:
                async with self.sem:
                    response = await self.client.models.generate_content(
                        model=selected_model,
                        contents=user,
                        config=config,
                    )
                return response.text or ""
            except APIError as exc:
                if exc.code != 429:
                    raise
                last_rate_limit = exc

            if attempt + 1 < self.RATE_LIMIT_ATTEMPTS:
                delay = _retry_delay(last_rate_limit, attempt)
                log.warning("Gemini rate limited; retrying in %.2fs", delay)
                await asyncio.sleep(delay)

        raise LLMRateLimitError(
            f"Gemini rate limit persisted after {self.RATE_LIMIT_ATTEMPTS} attempts"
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
            raw = await self.chat(
                prompt_system + corrective_instruction,
                user,
                json_mode=use_json_mode,
                model=model,
                max_tokens=output_budget,
                temperature=temperature if attempt == 0 else min(0.5, temperature + 0.15 * attempt),
            )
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


def _retry_delay(error: APIError | None, attempt: int) -> float:
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", {})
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
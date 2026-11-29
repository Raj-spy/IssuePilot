from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from groq import APIConnectionError, APIStatusError, AsyncGroq, RateLimitError
from pydantic import BaseModel

from .config import Settings

log = logging.getLogger("llm")


class LLM:
    """Thin Groq wrapper: global concurrency cap, retry/backoff on 429, tolerant JSON parsing."""

    def __init__(self, s: Settings, concurrency: int = 4):
        self.client = AsyncGroq(api_key=s.groq_api_key)
        self.model = s.model
        self.sem = asyncio.Semaphore(concurrency)

    async def chat(self, system: str, user: str, *, json_mode: bool = False,
                   temperature: float = 0.2, max_tokens: int = 2048, model: str | None = None) -> str:
        selected_model = model or self.model
        reasoning = selected_model.startswith(("openai/gpt-oss", "qwen/"))
        kw: dict[str, Any] = {
            "model": selected_model,
            "temperature": temperature,
            "max_tokens": max_tokens + (2000 if reasoning else 0),
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        if json_mode:
            kw["response_format"] = {"type": "json_object"}
        if selected_model.startswith("openai/gpt-oss"):
            kw["reasoning_effort"] = "low"
        for attempt in range(6):
            try:
                async with self.sem:
                    r = await self.client.chat.completions.create(**kw)  # type: ignore[call-overload]
                text = r.choices[0].message.content or ""
                if text.strip():
                    return text
                kw["max_tokens"] = int(kw["max_tokens"] * 1.5)  # empty reply: retry with more room
            except RateLimitError:
                wait = min(60, 5 * (2 ** attempt))
                log.warning("Groq rate limit, sleeping %ss", wait)
                await asyncio.sleep(wait)
            except (APIConnectionError, APIStatusError) as e:
                code = getattr(e, "status_code", 500)
                if code < 500 and code != 400:
                    raise
                if code == 400 and json_mode:
                    kw.pop("response_format", None)  # json_validate_failed: retry in plain mode
                await asyncio.sleep(2 ** attempt)
        raise RuntimeError("LLM call failed after retries")

    async def json(self, system: str, user: str, *, schema: type[BaseModel],
                   model: str | None = None, **kw) -> dict:
        raw = await self.chat(system + "\nRespond with a single valid JSON object only.", user,
                              json_mode=True, model=model, **kw)
        return schema.model_validate(parse_json(raw)).model_dump()


def parse_json(raw: str) -> dict:
    raw = raw.strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(raw[start:end + 1])
        except json.JSONDecodeError:
            pass
    raise ValueError(f"LLM returned invalid JSON: {raw[:200]}")
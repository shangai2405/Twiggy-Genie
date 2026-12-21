"""Thin wrapper over any OpenAI-compatible chat-completions endpoint
(Gemini's OpenAI endpoint by default; Groq, OpenRouter, OpenAI work by
changing LLM_BASE_URL / LLM_MODEL)."""
import asyncio
import random
from dataclasses import dataclass, field

from openai import APIConnectionError, APIStatusError, AsyncOpenAI

from app.config import Settings, get_settings


@dataclass
class Usage:
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    llm_ms: float = 0.0
    errors: list[str] = field(default_factory=list)

    def cost_usd(self, s: Settings | None = None) -> float:
        s = s or get_settings()
        return round(self.prompt_tokens / 1e6 * s.llm_price_in_per_m + self.completion_tokens / 1e6 * s.llm_price_out_per_m, 6)


class LLMNotConfigured(RuntimeError):
    pass


class LLM:
    def __init__(self, settings: Settings | None = None):
        self.s = settings or get_settings()
        if not self.s.llm_api_key:
            raise LLMNotConfigured("LLM_API_KEY is not set. Put a free Gemini (or Groq/OpenRouter) key in backend/.env.")
        self.client = AsyncOpenAI(base_url=self.s.llm_base_url, api_key=self.s.llm_api_key, max_retries=0, timeout=60)

    async def chat(self, messages: list[dict], tools: list[dict], usage: Usage) -> dict:
        """Returns the assistant message as a plain dict (round-trippable into the next request,
        which preserves provider extras such as Gemini thought signatures)."""
        kwargs = dict(model=self.s.llm_model, messages=messages, temperature=self.s.llm_temperature)
        if tools:
            kwargs.update(tools=tools, tool_choice="auto")
        if self.s.llm_reasoning_effort:
            kwargs["reasoning_effort"] = self.s.llm_reasoning_effort
        delay = 2.0
        for attempt in range(5):
            t0 = asyncio.get_running_loop().time()
            try:
                resp = await self.client.chat.completions.create(**kwargs)
                usage.llm_ms += (asyncio.get_running_loop().time() - t0) * 1000
                usage.llm_calls += 1
                if resp.usage:
                    usage.prompt_tokens += resp.usage.prompt_tokens or 0
                    usage.completion_tokens += resp.usage.completion_tokens or 0
                msg = resp.choices[0].message.model_dump(exclude_none=True)
                msg["role"] = "assistant"
                msg.pop("refusal", None)
                msg.pop("annotations", None)
                return msg
            except APIStatusError as e:
                retryable = e.status_code in (429, 500, 502, 503, 504)
                usage.errors.append(f"{e.status_code}")
                if not retryable or attempt == 4:
                    raise
            except APIConnectionError:
                usage.errors.append("connection")
                if attempt == 4:
                    raise
            await asyncio.sleep(delay + random.random())
            delay = min(delay * 2, 30)
        raise RuntimeError("unreachable")

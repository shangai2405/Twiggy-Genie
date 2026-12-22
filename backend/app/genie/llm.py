"""Thin wrapper over any OpenAI-compatible chat-completions endpoint
(Gemini's OpenAI endpoint by default; Groq, OpenRouter, OpenAI work by
changing LLM_BASE_URL / LLM_MODEL).

Free-tier models are often overloaded (429/503), so this module:
- tries the models in LLM_MODEL + LLM_FALLBACK_MODELS one attempt each per round, moving to the
  next model immediately instead of waiting on an overloaded one;
- remembers which model last answered and tries it first for a while ("sticky");
- puts models that were just overloaded at the back of the line for a cooldown;
- caps the total time one call may spend (LLM_CALL_BUDGET_SECONDS);
- skips fallback models whose name the provider rejects, and drops reasoning_effort for models
  that don't accept it.
The per-model status is shown on /api/health so failures can be diagnosed without the API key."""
import asyncio
import logging
import random
import re
import time
from dataclasses import dataclass, field

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI

from app.config import Settings, get_settings

RETRYABLE = (429, 500, 502, 503, 504)
COOLDOWN_SECONDS = 90     # an overloaded model goes to the back of the line for this long
STICKY_SECONDS = 600      # a model that just answered is tried first for this long
log = logging.getLogger("twiggy.llm")

# Process-wide model health: {model: {"status": str, "at": float, "ok_at": float, "fail_at": float}}
MODEL_STATE: dict[str, dict] = {}
_BAD_MODELS: set[str] = set()   # names the provider rejected (400/404); never retried in this process


def clean_model_name(name: str) -> str:
    """Tolerate common env-var mistakes: quotes, spaces, 'models/' prefix, display-name casing."""
    n = name.strip().strip("'\"").strip()
    if n.lower().startswith("models/"):
        n = n[len("models/"):]
    return re.sub(r"\s+", "-", n).lower()


def model_list(primary: str, fallbacks: str) -> list[str]:
    out: list[str] = []
    for m in [primary] + re.split(r"[,;]", fallbacks or ""):
        m = clean_model_name(m)
        if m and m not in out:
            out.append(m)
    return out


def _record(model: str, status: str) -> None:
    now = time.time()
    st = MODEL_STATE.setdefault(model, {})
    st["status"], st["at"] = status, now
    if status == "ok":
        st["ok_at"] = now
    else:
        st["fail_at"] = now


def ordered_models(models: list[str], now: float | None = None) -> list[str]:
    """Recently-working models first, then untried/healthy ones in configured order, then models
    that were overloaded in the last COOLDOWN_SECONDS. Rejected names are left out (unless that
    would leave nothing to try)."""
    now = now or time.time()
    usable = [m for m in models if m not in _BAD_MODELS] or list(models)

    def key(item: tuple[int, str]):
        idx, m = item
        st = MODEL_STATE.get(m, {})
        ok_at, fail_at = st.get("ok_at", 0), st.get("fail_at", 0)
        recently_ok = ok_at > fail_at and now - ok_at < STICKY_SECONDS
        cooling = fail_at > ok_at and now - fail_at < COOLDOWN_SECONDS
        return (0 if recently_ok else 2 if cooling else 1, -ok_at if recently_ok else 0, idx)

    return [m for _, m in sorted(enumerate(usable), key=key)]


def models_status(models: list[str]) -> list[dict]:
    now = time.time()
    out = []
    for m in models:
        st = MODEL_STATE.get(m)
        out.append({"model": m, "last": st["status"] if st else "not tried yet",
                    "seconds_ago": round(now - st["at"]) if st else None,
                    **({"rejected_name": True} if m in _BAD_MODELS else {})})
    return out


@dataclass
class Usage:
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    llm_ms: float = 0.0
    errors: list[str] = field(default_factory=list)
    models_used: list[str] = field(default_factory=list)

    def cost_usd(self, s: Settings | None = None) -> float:
        s = s or get_settings()
        return round(self.prompt_tokens / 1e6 * s.llm_price_in_per_m + self.completion_tokens / 1e6 * s.llm_price_out_per_m, 6)


class LLMNotConfigured(RuntimeError):
    pass


class LLMUnavailable(RuntimeError):
    """Every configured model was overloaded or unreachable within the time budget."""


class LLM:
    def __init__(self, settings: Settings | None = None):
        self.s = settings or get_settings()
        if not self.s.llm_api_key:
            raise LLMNotConfigured("LLM_API_KEY is not set. Put a free Gemini (or Groq/OpenRouter) key in backend/.env.")
        self.client = AsyncOpenAI(base_url=self.s.llm_base_url, api_key=self.s.llm_api_key, max_retries=0,
                                  timeout=self.s.llm_request_timeout_seconds)
        self.models = model_list(self.s.llm_model, self.s.llm_fallback_models)
        self._no_reasoning: set[str] = set()

    async def chat(self, messages: list[dict], tools: list[dict], usage: Usage) -> dict:
        """Returns the assistant message as a plain dict (round-trippable into the next request,
        which preserves provider extras such as Gemini thought signatures)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.s.llm_call_budget_seconds
        last_error: Exception | None = None
        delay = 1.0
        for round_no in range(self.s.llm_max_rounds):
            for model in ordered_models(self.models):
                if loop.time() >= deadline:
                    break
                try:
                    return await self._call(model, messages, tools, usage)
                except APIStatusError as e:
                    usage.errors.append(f"{model}:{e.status_code}")
                    if e.status_code in RETRYABLE:
                        _record(model, f"overloaded ({e.status_code})")
                        last_error = e
                        continue
                    if e.status_code in (400, 404) and model != self.models[0]:
                        # A misconfigured fallback must not break the chat: skip it for good.
                        _record(model, f"rejected ({e.status_code})")
                        _BAD_MODELS.add(model)
                        log.warning("fallback model %r rejected (%s): %s", model, e.status_code, e)
                        continue
                    _record(model, f"error ({e.status_code})")
                    raise  # a real error on the primary (bad request, bad key): surface it
                except (APITimeoutError, APIConnectionError) as e:
                    usage.errors.append(f"{model}:{type(e).__name__}")
                    _record(model, "timeout" if isinstance(e, APITimeoutError) else "unreachable")
                    last_error = e
            remaining = deadline - loop.time()
            if remaining <= 0 or round_no == self.s.llm_max_rounds - 1:
                break
            await asyncio.sleep(min(delay + random.random(), max(0.0, remaining)))
            delay = min(delay * 2, 6)
        raise LLMUnavailable(
            "All AI models are busy right now (the free tier is overloaded). Please try again in a minute."
        ) from last_error

    async def _call(self, model: str, messages: list[dict], tools: list[dict], usage: Usage) -> dict:
        kwargs = dict(model=model, messages=messages, temperature=self.s.llm_temperature)
        if tools:
            kwargs.update(tools=tools, tool_choice="auto")
        if self.s.llm_reasoning_effort and model not in self._no_reasoning:
            kwargs["reasoning_effort"] = self.s.llm_reasoning_effort
        t0 = asyncio.get_running_loop().time()
        try:
            resp = await self.client.chat.completions.create(**kwargs)
        except APIStatusError as e:
            if e.status_code == 400 and "reasoning_effort" in kwargs:
                # Some models reject the reasoning setting; remember that and retry this model once without it.
                self._no_reasoning.add(model)
                kwargs.pop("reasoning_effort")
                resp = await self.client.chat.completions.create(**kwargs)
            else:
                raise
        usage.llm_ms += (asyncio.get_running_loop().time() - t0) * 1000
        usage.llm_calls += 1
        _record(model, "ok")
        if model not in usage.models_used:
            usage.models_used.append(model)
        if resp.usage:
            usage.prompt_tokens += resp.usage.prompt_tokens or 0
            usage.completion_tokens += resp.usage.completion_tokens or 0
        msg = resp.choices[0].message.model_dump(exclude_none=True)
        msg["role"] = "assistant"
        msg.pop("refusal", None)
        msg.pop("annotations", None)
        return msg

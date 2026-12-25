"""Thin wrapper over any OpenAI-compatible chat-completions endpoint
(Gemini's OpenAI endpoint by default; Groq, OpenRouter, OpenAI work by
changing LLM_BASE_URL / LLM_MODEL).

Free-tier models are often overloaded (429/503), so this module:
- tries the models in LLM_MODEL + LLM_FALLBACK_MODELS one attempt each per round, moving to the
  next model immediately when one says it is overloaded;
- doesn't wait for a model that hangs: after LLM_HEDGE_SECONDS the next one is started alongside it
  and the first answer wins;
- remembers which model last answered and tries it first for a while ("sticky");
- puts models that were just overloaded at the back of the line for a cooldown;
- caps the total time one call may spend (LLM_CALL_BUDGET_SECONDS);
- goes on to a second provider, if there is one (LLM2_*): the first one's quota covers all of its models;
- skips fallback models whose name the provider doesn't know, and drops reasoning_effort for models
  that don't accept it.
The per-model status is shown on /api/health so failures can be diagnosed without the API key."""
import asyncio
import base64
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
_BAD_MODELS: set[str] = set()   # names the provider doesn't know; never retried in this process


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


def all_models(s: Settings) -> tuple[list[str], list[str]]:
    """(the first provider's models, the second's)"""
    first = model_list(s.llm_model, s.llm_fallback_models)
    second = [m for m in model_list("", s.llm2_models) if m not in first] if s.llm2_base_url and s.llm2_api_key else []
    return first, second


def _plain(messages: list[dict]) -> list[dict]:
    """The messages without what only the provider they came from understands, e.g. Gemini's thought signatures."""
    out = []
    for m in messages:
        m = {k: v for k, v in m.items() if k in ("role", "content", "tool_calls", "tool_call_id")}
        if m.get("tool_calls"):
            m["tool_calls"] = [{"id": c["id"], "type": "function", "function": {k: c["function"][k] for k in ("name", "arguments")}} for c in m["tool_calls"]]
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
    second: list[str] | tuple = ()              # the second provider's models, and how to reach them
    client2: AsyncOpenAI | None = None

    def __init__(self, settings: Settings | None = None):
        self.s = settings or get_settings()
        if not self.s.llm_api_key:
            raise LLMNotConfigured("LLM_API_KEY is not set. Put a free Gemini (or Groq/OpenRouter) key in backend/.env.")
        self.client = AsyncOpenAI(base_url=self.s.llm_base_url, api_key=self.s.llm_api_key, max_retries=0,
                                  timeout=self.s.llm_request_timeout_seconds)
        first, self.second = all_models(self.s)
        self.models = first + self.second
        if self.second:
            self.client2 = AsyncOpenAI(base_url=self.s.llm2_base_url, api_key=self.s.llm2_api_key, max_retries=0,
                                       timeout=self.s.llm_request_timeout_seconds)
        self._no_reasoning: set[str] = set()

    async def chat(self, messages: list[dict], tools: list[dict], usage: Usage, tool_choice: str = "auto") -> dict:
        """Returns the assistant message as a plain dict (round-trippable into the next request,
        which preserves provider extras such as Gemini thought signatures)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.s.llm_call_budget_seconds
        errors: list[Exception] = []
        failed: set[asyncio.Task] = set()
        delay = 1.0
        running: dict[asyncio.Task, tuple[str, float]] = {}    # attempt -> (model, started)

        async def first_answer(wait_until: float, newest: asyncio.Task | None = None) -> dict | None:
            """The first running attempt to succeed. None when time is up, all have failed, or the newest one has."""
            while running and newest not in failed and (left := min(wait_until, deadline) - loop.time()) > 0:
                done, _ = await asyncio.wait(running, timeout=left, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    running.pop(task)
                    answer = task.result()          # raises on a real error, e.g. a bad API key
                    if isinstance(answer, dict):
                        return answer
                    failed.add(task)
                    errors.append(answer)
            return None

        try:
            for round_no in range(self.s.llm_max_rounds):
                for model in ordered_models(self.models):
                    if loop.time() >= deadline:
                        break
                    if any(model == m for m, _ in running.values()):   # still thinking since the last round
                        continue
                    attempt = asyncio.create_task(self._attempt(model, messages, tools, usage, tool_choice))
                    running[attempt] = (model, loop.time())
                    if answer := await first_answer(loop.time() + self.s.llm_hedge_seconds, attempt):
                        return answer
                if round_no == self.s.llm_max_rounds - 1:
                    if answer := await first_answer(deadline):
                        return answer
                    break
                if deadline - loop.time() <= 0:
                    break
                pause = loop.time() + delay + random.random()
                if answer := await first_answer(pause):
                    return answer
                await asyncio.sleep(max(0.0, min(pause, deadline) - loop.time()))
                delay = min(delay * 2, 6)
        finally:
            for task, (model, started) in running.items():
                task.cancel()
                if loop.time() - started >= self.s.llm_hedge_seconds:
                    _record(model, "slow")          # to the back of the line for a while
        raise LLMUnavailable(
            "All AI models are busy right now (the free tier is overloaded). Please try again in a minute."
        ) from (errors[-1] if errors else None)

    async def transcribe(self, wav: bytes, prompt: str) -> str:
        """Speech to text. Tries the models one after another; a model that can't take audio is skipped, not banned."""
        content = [{"type": "text", "text": prompt},
                   {"type": "input_audio", "input_audio": {"data": base64.b64encode(wav).decode(), "format": "wav"}}]
        failed: Exception | None = None
        for model in ordered_models([m for m in self.models if m not in self.second]):
            try:
                resp = await self.client.chat.completions.create(model=model, messages=[{"role": "user", "content": content}],
                                                                 temperature=0, timeout=self.s.transcribe_timeout_seconds)
                _record(model, "ok")
                return (resp.choices[0].message.content or "").strip()
            except APIStatusError as e:
                if e.status_code in (401, 403):
                    raise
                if e.status_code in RETRYABLE:
                    _record(model, f"overloaded ({e.status_code})")
                failed = e
            except (APITimeoutError, APIConnectionError) as e:
                failed = e
            log.warning("transcription failed on %s: %s", model, " ".join(str(failed).split())[:200])
        raise LLMUnavailable("Voice is busy right now. Please try again, or type your message.") from failed

    async def _attempt(self, model: str, messages: list[dict], tools: list[dict], usage: Usage, tool_choice: str) -> dict | Exception:
        """One try on one model. Returns the error instead of raising it when another model may do better."""
        try:
            return await self._call(model, messages, tools, usage, tool_choice)
        except APIStatusError as e:
            usage.errors.append(f"{model}:{e.status_code}")
            if e.status_code in RETRYABLE:
                _record(model, f"overloaded ({e.status_code})")
                return e
            if e.status_code in (400, 404) and model != self.models[0]:
                # A misconfigured fallback must not break the chat. A name the provider doesn't know is skipped for good.
                # Any other 400 may be about this one request, so then the model only goes to the back of the line for a while.
                _record(model, f"rejected ({e.status_code})")
                if e.status_code == 404 or "model name" in str(e).lower():
                    _BAD_MODELS.add(model)
                log.warning("fallback model %r rejected (%s): %s", model, e.status_code, e)
                return e
            _record(model, f"error ({e.status_code})")
            if e.status_code in (401, 403) and self.second:        # one provider's key has expired or was withdrawn: the other one's still works
                return e
            raise  # a real error on the primary (bad request, bad key): surface it
        except (APITimeoutError, APIConnectionError) as e:
            usage.errors.append(f"{model}:{type(e).__name__}")
            _record(model, "timeout" if isinstance(e, APITimeoutError) else "unreachable")
            return e

    async def _call(self, model: str, messages: list[dict], tools: list[dict], usage: Usage, tool_choice: str) -> dict:
        client = self.client2 if model in self.second else self.client
        kwargs = dict(model=model, messages=_plain(messages) if model in self.second else messages, temperature=self.s.llm_temperature)
        if tools:
            kwargs.update(tools=tools, tool_choice=tool_choice)
        if self.s.llm_reasoning_effort and model not in self._no_reasoning:
            kwargs["reasoning_effort"] = self.s.llm_reasoning_effort
        t0 = asyncio.get_running_loop().time()
        try:
            resp = await client.chat.completions.create(**kwargs)
        except APIStatusError as e:
            if e.status_code == 400 and "reasoning_effort" in kwargs:
                # Some models reject the reasoning setting; remember that and retry this model once without it.
                self._no_reasoning.add(model)
                kwargs.pop("reasoning_effort")
                resp = await client.chat.completions.create(**kwargs)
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

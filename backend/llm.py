"""Single shared gateway to the Groq LLM API.

* one ``AsyncGroq`` client per process (connection reuse), created lazily;
* a concurrency semaphore plus an async sliding-window RPM limiter guarded by a lock
  (the previous limiter mutated global state without one, so concurrent callers
  raced past the limit);
* JSON mode (``response_format=json_object``) instead of scraping JSON out of
  markdown fences;
* when no API key is configured every call returns ``None`` immediately instead of
  burning retries against an unauthenticated endpoint.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from typing import Any

from config import get_settings

logger = logging.getLogger(__name__)

_MAX_PROMPT_CHARS = 12_000


def estimate_tokens(text: str) -> int:
    """Rough token count for budgeting (~3 characters per token: errs high)."""
    return int(len(text) / 3.0) + 1


class _RateLimiter:
    """Sliding 60 s window over both requests (``rpm``) and tokens (``tpm``).

    Groq's free tier allows ~8k tokens per minute and rejects a request whose prompt
    plus ``max_tokens`` would exceed what is left, so callers reserve that amount up
    front and :meth:`settle` replaces it with the real usage once the call returns.
    ``tpm=0`` disables the token budget.
    """

    def __init__(self, rpm: int, tpm: int = 0) -> None:
        self.rpm = rpm
        self.tpm = tpm
        self._calls: deque[list[float]] = deque()  # [timestamp, tokens]
        self._lock = asyncio.Lock()

    def _used(self) -> int:
        return int(sum(c[1] for c in self._calls))

    async def acquire(self, tokens: int = 0) -> list[float]:
        if self.tpm:
            tokens = min(tokens, self.tpm)
        while True:
            async with self._lock:
                now = time.monotonic()
                while self._calls and now - self._calls[0][0] >= 60.0:
                    self._calls.popleft()
                fits = not self.tpm or self._used() + tokens <= self.tpm
                if len(self._calls) < self.rpm and fits:
                    entry = [now, float(tokens)]
                    self._calls.append(entry)
                    return entry
                wait = 60.0 - (now - self._calls[0][0]) + 0.05
            logger.info(
                "LLM budget reached (%d rpm / %d tpm); waiting %.1fs", self.rpm, self.tpm, wait
            )
            await asyncio.sleep(wait)

    def settle(self, entry: list[float], actual_tokens: int | None) -> None:
        if actual_tokens is not None:
            entry[1] = float(actual_tokens)


class LLMClient:
    def __init__(self) -> None:
        s = get_settings()
        self.enabled = s.llm_enabled
        self.model = s.groq_model
        self.timeout = s.groq_timeout
        self._api_key = s.groq_api_key
        self._client = None
        self._semaphore = asyncio.Semaphore(s.groq_max_concurrency)
        self._limiter = _RateLimiter(s.groq_rate_limit_rpm, s.groq_rate_limit_tpm)

    def _get_client(self):
        if self._client is None:
            from groq import AsyncGroq

            # The SDK retries 429/5xx with backoff itself; keep it modest so a
            # single slow paper cannot stall an orchestration for minutes.
            self._client = AsyncGroq(api_key=self._api_key, max_retries=2, timeout=self.timeout)
        return self._client

    async def chat_json(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int = 1024,
        temperature: float = 0.3,
    ) -> dict[str, Any] | None:
        """Return the model's JSON object, or ``None`` if disabled / failed / unparsable."""
        if not self.enabled:
            return None
        user = user[:_MAX_PROMPT_CHARS]
        prompt_tokens = estimate_tokens(system) + estimate_tokens(user) + 20
        if self._limiter.tpm:  # a request larger than the whole budget is always refused
            max_tokens = max(64, min(max_tokens, int(self._limiter.tpm * 0.95) - prompt_tokens))
        entry = await self._limiter.acquire(prompt_tokens + max_tokens)
        async with self._semaphore:
            try:
                res = await self._get_client().chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    temperature=temperature,
                    max_tokens=max_tokens,
                    response_format={"type": "json_object"},
                )
            except Exception as exc:  # network, auth, rate-limit after SDK retries
                logger.warning("LLM call failed: %s", exc)
                return None
        usage = getattr(res, "usage", None)
        self._limiter.settle(entry, getattr(usage, "total_tokens", None))
        content = (res.choices[0].message.content or "").strip()
        try:
            data = json.loads(content)
        except json.JSONDecodeError:
            logger.warning("LLM returned non-JSON content (%d chars)", len(content))
            return None
        return data if isinstance(data, dict) else None


_llm: LLMClient | None = None


async def check_model(llm: LLMClient) -> str | None:
    """Startup check: a problem with the configured model, or None if it is usable.

    A retired model makes every LLM call fail with 404, which the agents absorb as
    "no summary" — so it must be reported loudly once, at boot.
    """
    if not llm.enabled:
        return None
    try:
        models = await llm._get_client().models.list()
        ids = {m.id for m in models.data}
    except Exception as exc:
        return f"could not list Groq models: {exc}"
    if llm.model not in ids:
        return f"GROQ_MODEL '{llm.model}' is not available to this key; choose one of {sorted(ids)}"
    return None


def get_llm() -> LLMClient:
    global _llm
    if _llm is None:
        _llm = LLMClient()
    return _llm


def reset_llm() -> None:
    """Drop the cached client (tests / settings reload)."""
    global _llm
    _llm = None

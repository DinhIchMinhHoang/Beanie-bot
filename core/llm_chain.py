"""Client-side OpenRouter model fallback chain: free models first, cheap paid models after. Pure logic."""

import asyncio
import logging
import time
from datetime import datetime, timedelta

import pytz

from core.audit import audit

DEFAULT_MODELS = (
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "qwen/qwen3.7-flash",
    "deepseek/deepseek-v4-flash",
    "openai/gpt-oss-20b",  # last: replied in English in the live eval (inj_op), keep as final fallback only
)
VN_TZ = pytz.timezone("Asia/Ho_Chi_Minh")
MAX_WAIT_PER_MODEL = 10      # seconds of backoff sleeping per model per request
BAD_OUTPUT_LIMIT = 3         # consecutive bad outputs before a short cooldown
BAD_OUTPUT_COOLDOWN = 300    # seconds
EMPTY_LENGTH = "empty_length"  # finish_reason=length with no content and no tool_calls
MODELS_URL ="https://openrouter.ai/api/v1/models"


class AllModelsFailed(Exception):
    pass


def is_free(model):
    return model.endswith(":free")


def parse_models(models_env=None, model_env=None):
    """OPENROUTER_MODELS wins; else legacy OPENROUTER_MODEL goes first, then the default tail. No duplicates."""
    if models_env and models_env.strip():
        raw = models_env.split(",")
    else:
        raw = ([model_env] if model_env and model_env.strip() else []) + list(DEFAULT_MODELS)
    out = []
    for m in (r.strip() for r in raw):
        if m and m not in out:
            out.append(m)
    return out


def _status(exc):
    s = getattr(exc, "status_code", None)
    return s if isinstance(s, int) else None


def _retry_after(exc):
    try:
        return float(exc.response.headers.get("retry-after"))
    except Exception:
        return None


def _is_transient(exc):
    return isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError)) or any(
        k in type(exc).__name__ for k in ("Timeout", "Connection"))


class _BadResponse(Exception):
    """Well-formed HTTP but unusable body (finish_reason error / no choices)."""


class LLMChain:
    def __init__(self, models, call, *, retries=2, free_base=600, cooldown_max=3600, paid_daily_limit=300,
                 clock=time.time, sleep=asyncio.sleep):
        self.models = list(models)
        self.call = call
        self.retries = max(1, int(retries))  # total attempts per model per request
        self.free_base = free_base
        self.cooldown_max = cooldown_max
        self.paid_daily_limit = paid_daily_limit
        self.clock = clock
        self.sleep = sleep
        self._until = {}   # model -> epoch cooldown end
        self._fails = {}   # model -> consecutive failures
        self._bad = {}     # model -> consecutive bad outputs
        self._day = None
        self._counts = {}  # model -> requests today (VN day)
        self._limit_logged = False

    # ---- time helpers
    def _now_dt(self):
        return datetime.fromtimestamp(self.clock(), VN_TZ)

    def _roll_day(self):
        day = self._now_dt().date()
        if day != self._day:
            self._day, self._counts, self._limit_logged = day, {}, False

    def _next_midnight(self):
        now = self._now_dt()
        nxt = VN_TZ.localize(datetime.combine(now.date() + timedelta(days=1), datetime.min.time()))
        return nxt.timestamp()

    def paid_used_today(self):
        self._roll_day()
        return sum(n for m, n in self._counts.items() if not is_free(m))

    # ---- state
    def _cooldown(self, model, reason, until=None):
        if until is None:
            self._fails[model] = self._fails.get(model, 0) + 1
            secs = min(self.free_base * 2 ** (self._fails[model] - 1), self.cooldown_max)
            until = self.clock() + secs
        self._until[model] = until
        logging.info("llm_cooldown model=%s seconds=%d reason=%s", model, until - self.clock(), reason)

    def in_cooldown(self, model):
        return self._until.get(model, 0) > self.clock()

    def report_bad_output(self, model):
        self._bad[model] = self._bad.get(model, 0) + 1
        if self._bad[model] >= BAD_OUTPUT_LIMIT:
            self._bad[model] = 0
            self._cooldown(model, "bad_output", until=self.clock() + BAD_OUTPUT_COOLDOWN)

    def report_good_output(self, model):
        self._bad[model] = 0

    # ---- core
    @staticmethod
    def _check(resp):
        choices = getattr(resp, "choices", None)
        if not choices:
            raise _BadResponse("empty_choices")
        if getattr(choices[0], "finish_reason", None) == "error":
            raise _BadResponse("finish_reason_error")
        m = choices[0].message
        if getattr(choices[0], "finish_reason", None) == "length" and not getattr(m, "content", None) \
                and not getattr(m, "tool_calls", None):
            raise _BadResponse(EMPTY_LENGTH)  # reasoning model spent all max_tokens thinking

    async def _try_model(self, model, messages, tools):
        """Returns (response, None) or (None, reason). Unknown exceptions propagate."""
        waited = 0.0
        reason = "failed"
        for attempt in range(self.retries):
            try:
                resp = await self.call(model, messages, tools)
                self._check(resp)
                return resp, None
            except _BadResponse as e:
                reason, delay = str(e), None
                if reason == EMPTY_LENGTH:
                    # same model + same max_tokens would starve again: quality failure, go to the next model (no cooldown)
                    self.report_bad_output(model)
                    return None, reason
            except Exception as e:
                status, text = _status(e), str(e).lower()
                if status == 429:
                    if "per-day" in text or "daily" in text:
                        self._cooldown(model, "daily_quota", until=self._next_midnight())
                        return None, "daily_quota"
                    reason, delay = "http_429", _retry_after(e)
                elif status is not None and status >= 500:
                    reason, delay = f"http_{status}", _retry_after(e)
                elif status in (400, 401, 402, 403, 404) or "no endpoints found" in text \
                        or "does not support tools" in text:
                    return None, f"http_{status}" if status else "unsupported"
                elif _is_transient(e):
                    reason, delay = "timeout_or_connection", None
                else:
                    raise
            if attempt + 1 < self.retries:
                delay = 0.5 * 2 ** attempt if delay is None else delay
                delay = min(delay, MAX_WAIT_PER_MODEL - waited)
                waited += delay
                await self.sleep(max(delay, 0))
        return None, reason

    async def complete(self, messages, tools):
        self._roll_day()
        prev, prev_reason = None, None
        for model in self.models:
            if self.in_cooldown(model):
                continue
            if not is_free(model) and self.paid_used_today() >= self.paid_daily_limit:
                if not self._limit_logged:
                    self._limit_logged = True
                    logging.warning("llm_paid_limit limit=%d model=%s", self.paid_daily_limit, model)
                    audit("llm_paid_limit", limit=self.paid_daily_limit, model=model)
                continue
            if prev:
                logging.info("llm_switch from=%s to=%s reason=%s", prev, model, prev_reason)
                audit("llm_switch", frm=prev, to=model, reason=prev_reason)
            resp, reason = await self._try_model(model, messages, tools)
            if resp is not None:
                self._fails[model] = 0
                self._roll_day()
                self._counts[model] = self._counts.get(model, 0) + 1
                return resp, model
            if reason != EMPTY_LENGTH and not self.in_cooldown(model):
                self._cooldown(model, reason)
            prev, prev_reason = model, reason
        logging.warning("llm_switch from=%s to=none reason=all_failed", prev or "none")
        audit("llm_all_failed", frm=prev or "none", reason=prev_reason)
        raise AllModelsFailed(f"all models failed or unavailable (last={prev}, reason={prev_reason})")


async def check_models(models, url=MODELS_URL, timeout=10):
    """Non-fatal startup check against the public catalog. Returns warning strings (also logged)."""
    import aiohttp
    warnings = []
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
            async with s.get(url) as r:
                catalog = {m["id"]: m for m in (await r.json()).get("data", [])}
    except Exception as e:
        logging.warning("llm_catalog_check failed: %s", type(e).__name__)
        return warnings
    for m in models:
        if m not in catalog:
            warnings.append(f"llm_catalog model={m} missing")
        elif "tools" not in (catalog[m].get("supported_parameters") or []):
            warnings.append(f"llm_catalog model={m} lacks tools")
    for w in warnings:
        logging.warning(w)
    return warnings

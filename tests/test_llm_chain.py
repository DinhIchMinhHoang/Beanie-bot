"""OpenRouter fallback chain: pure-logic tests with fake clock/call/sleep, plus an ai_chat-level test."""
import logging
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from core.llm_chain import DEFAULT_MODELS, VN_TZ, AllModelsFailed, LLMChain, parse_models
from features.ai_chat import AIChatFeature
from tests.conftest import TEST_GUILD_ID
from tests.test_group6_agent import FakeClient, _message, _resp, _run

FREE1, FREE2, PAID1, PAID2 = "a/one:free", "b/two:free", "c/paid", "d/paid2"


class Err(Exception):
    def __init__(self, status=None, msg="x", retry_after=None):
        super().__init__(msg)
        self.status_code = status
        if retry_after is not None:
            self.response = SimpleNamespace(headers={"retry-after": str(retry_after)})


def ok(content="hi", finish="stop"):
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish, message=SimpleNamespace(content=content))])


class Rig:
    """Scripted per-model behavior: model -> list of outcomes (last repeats)."""

    def __init__(self, script, models=(FREE1, FREE2, PAID1), **kw):
        self.script = {m: list(v) for m, v in script.items()}
        self.calls, self.sleeps = [], []
        self.now = VN_TZ.localize(datetime(2026, 1, 1, 12, 0)).timestamp()
        self.chain = LLMChain(list(models), self._call, clock=lambda: self.now, sleep=self._sleep, **kw)

    async def _call(self, model, messages, tools):
        self.calls.append(model)
        s = self.script.get(model, [ok(model)])
        item = s.pop(0) if len(s) > 1 else s[0]
        if isinstance(item, Exception):
            raise item
        return item

    async def _sleep(self, d):
        self.sleeps.append(d)


async def test_429_retries_then_falls_to_second_free():
    r = Rig({FREE1: [Err(429)], FREE2: [ok("two")]})
    resp, model = await r.chain.complete([], [])
    assert model == FREE2 and r.calls == [FREE1, FREE1, FREE2] and len(r.sleeps) == 1


async def test_cooldown_skips_then_model_returns_after_expiry():
    r = Rig({FREE1: [Err(500), Err(500), ok("one")]}, free_base=600)
    assert (await r.chain.complete([], []))[1] == FREE2
    r.calls.clear()
    assert (await r.chain.complete([], []))[1] == FREE2 and FREE1 not in r.calls
    r.now += 601
    assert (await r.chain.complete([], []))[1] == FREE1


async def test_cooldown_grows_and_success_resets():
    r = Rig({FREE1: [Err(500)]}, free_base=100, cooldown_max=250)
    await r.chain.complete([], [])
    assert r.chain._until[FREE1] - r.now == 100
    r.now += 101
    await r.chain.complete([], [])
    assert r.chain._until[FREE1] - r.now == 200
    r.now += 201
    await r.chain.complete([], [])
    assert r.chain._until[FREE1] - r.now == 250  # capped
    r.script[FREE1] = [ok()]
    r.now += 251
    assert (await r.chain.complete([], []))[1] == FREE1 and r.chain._fails[FREE1] == 0


@pytest.mark.parametrize("err", [Err(402), Err(404, "No endpoints found for x"), Err(400, "does not support tools")])
async def test_non_retryable_falls_through_without_retry(err):
    r = Rig({FREE1: [err], FREE2: [err]})
    assert (await r.chain.complete([], []))[1] == PAID1
    assert r.calls == [FREE1, FREE2, PAID1]


async def test_all_fail_raises_without_raw_text():
    r = Rig({m: [Err(500, "secret provider text")] for m in (FREE1, FREE2, PAID1)})
    with pytest.raises(AllModelsFailed) as ei:
        await r.chain.complete([], [])
    assert "secret" not in str(ei.value)


async def test_paid_limit_enforced_and_resets_at_vn_midnight():
    r = Rig({}, models=(PAID1, PAID2), paid_daily_limit=2)
    await r.chain.complete([], [])
    await r.chain.complete([], [])
    with pytest.raises(AllModelsFailed):
        await r.chain.complete([], [])
    assert r.chain.paid_used_today() == 2
    r.now = VN_TZ.localize(datetime(2026, 1, 2, 0, 0, 1)).timestamp()
    assert (await r.chain.complete([], []))[1] == PAID1


async def test_free_models_not_limited_by_paid_cap():
    r = Rig({}, paid_daily_limit=0)
    assert (await r.chain.complete([], []))[1] == FREE1


@pytest.mark.parametrize("bad", [ok(finish="error"), SimpleNamespace(choices=[])])
async def test_bad_response_is_retried(bad):
    r = Rig({FREE1: [bad, ok("one")]})
    assert (await r.chain.complete([], []))[1] == FREE1 and r.calls == [FREE1, FREE1]


async def test_timeout_is_retryable():
    r = Rig({FREE1: [TimeoutError(), ok()]})
    assert (await r.chain.complete([], []))[1] == FREE1


async def test_retry_after_honored_and_capped():
    r = Rig({FREE1: [Err(429, retry_after=3), ok()]})
    await r.chain.complete([], [])
    assert r.sleeps == [3]
    r = Rig({FREE1: [Err(429, retry_after=99), ok()]})
    await r.chain.complete([], [])
    assert r.sleeps == [10]


async def test_daily_quota_cools_until_next_vn_midnight():
    r = Rig({FREE1: [Err(429, "Rate limit exceeded: free-models-per-day")]})
    assert (await r.chain.complete([], []))[1] == FREE2
    assert r.calls == [FREE1, FREE2]  # no retry on daily quota
    assert r.chain._until[FREE1] == VN_TZ.localize(datetime(2026, 1, 2, 0, 0)).timestamp()


async def test_report_bad_output_cooldown_after_three():
    r = Rig({})
    r.chain.report_bad_output(FREE1)
    r.chain.report_bad_output(FREE1)
    r.chain.report_good_output(FREE1)
    r.chain.report_bad_output(FREE1)
    r.chain.report_bad_output(FREE1)
    assert not r.chain.in_cooldown(FREE1)
    r.chain.report_bad_output(FREE1)
    assert r.chain.in_cooldown(FREE1)
    assert (await r.chain.complete([], []))[1] == FREE2


async def test_switch_and_all_failed_are_logged(caplog):
    caplog.set_level(logging.INFO)
    r = Rig({FREE1: [Err(402)], FREE2: [Err(402)], PAID1: [Err(402)]})
    with pytest.raises(AllModelsFailed):
        await r.chain.complete([], [])
    assert f"llm_switch from={FREE1} to={FREE2} reason=http_402" in caplog.text
    assert any(rec.levelno == logging.WARNING and "llm_switch" in rec.message for rec in caplog.records)


def test_env_parsing():
    assert parse_models(None, None) == list(DEFAULT_MODELS)
    assert parse_models("x:free, y ,x:free", "ignored") == ["x:free", "y"]
    legacy = parse_models("", "my/model")
    assert legacy[0] == "my/model" and legacy[1:] == list(DEFAULT_MODELS)
    dup = parse_models(None, DEFAULT_MODELS[-1])
    assert dup == [DEFAULT_MODELS[-1]] + list(DEFAULT_MODELS[:-1])
    assert len(set(dup)) == len(dup)


# ---------------------------------------------------------------- ai_chat level

def _feature(mock_bot, mock_config, client, models):
    mock_config.AI_TIMEOUT_SECONDS = 45
    mock_config.AI_MAX_TOOL_ROUNDS = 4
    mock_config.OPENROUTER_MODELS = models
    with patch.object(AIChatFeature, "cooldown_check") as task:
        task.start = MagicMock()
        return AIChatFeature(mock_bot, client, mock_config)


async def test_turn_loop_uses_chain_and_passes_max_tokens(mock_bot, mock_config):
    client = FakeClient([Err(402), _resp("xin chao")])
    f = _feature(mock_bot, mock_config, client, [FREE1, PAID1])
    msg = _message()
    await _run(f, msg)
    assert [c["model"] for c in client.calls] == [FREE1, PAID1]
    assert client.calls[0]["max_tokens"] == 2000
    assert "extra_body" not in client.calls[0] and "provider" not in client.calls[0]
    assert msg.reply.call_args[0][0] == "xin chao"
    assert f.chain.paid_used_today() == 1


async def test_total_failure_gives_generic_message(mock_bot, mock_config):
    client = FakeClient([Err(500, "raw provider boom")])
    f = _feature(mock_bot, mock_config, client, [FREE1, PAID1])
    msg = _message()
    await _run(f, msg)
    text = msg.reply.call_args[0][0]
    assert "tạm nghỉ" in text and "boom" not in text
    assert f.chat_memory[TEST_GUILD_ID] == []
    assert f.ai_processing[TEST_GUILD_ID] is False

"""Group 12: AI_MAX_TOKENS default, empty-length handling, malformed tool-call args sanitising."""
from types import SimpleNamespace

from core.config import BotConfig
from features.ai_chat import EMPTY_REPLY_MSG
from tests.test_group6_agent import FakeClient, _message, _resp, _run, _tc
from tests.test_llm_chain import FREE1, PAID1, Rig, ok, _feature

LEN_EMPTY = SimpleNamespace(choices=[SimpleNamespace(
    finish_reason="length", message=SimpleNamespace(content=None, tool_calls=None))])


def test_max_tokens_default_2000():
    assert BotConfig.AI_MAX_TOKENS == 2000


async def test_chain_empty_length_goes_to_next_model_without_retry_or_cooldown():
    r = Rig({FREE1: [LEN_EMPTY]}, models=(FREE1, PAID1))
    resp, model = await r.chain.complete([], [])
    assert model == PAID1 and r.calls == [FREE1, PAID1]  # no same-model retry
    assert not r.chain.in_cooldown(FREE1) and r.chain._bad[FREE1] == 1


async def test_length_with_content_is_accepted():
    r = Rig({FREE1: [ok("partial", finish="length")]})
    assert (await r.chain.complete([], []))[1] == FREE1


async def test_empty_reply_gets_vietnamese_fallback(mock_bot, mock_config):
    f = _feature(mock_bot, mock_config, FakeClient([_resp(content=None)]), [FREE1])
    msg = _message()
    await _run(f, msg)
    assert msg.reply.call_args[0][0] == EMPTY_REPLY_MSG


async def test_all_models_empty_length_gives_generic_message(mock_bot, mock_config):
    f = _feature(mock_bot, mock_config, FakeClient([LEN_EMPTY]), [FREE1, PAID1])
    msg = _message()
    await _run(f, msg)
    assert "tạm nghỉ" in msg.reply.call_args[0][0]


async def test_malformed_tool_args_sanitised_in_history(mock_bot, mock_config):
    client = FakeClient([_resp(tool_calls=[_tc("a", "rank_help", "{}{}")]), _resp("xong")])
    f = _feature(mock_bot, mock_config, client, [FREE1])
    msg = _message()
    await _run(f, msg)
    asst = [m for m in client.calls[1]["messages"] if m.get("tool_calls")][0]
    assert asst["tool_calls"][0]["function"]["arguments"] == "{}"
    tool = [m for m in client.calls[1]["messages"] if m["role"] == "tool"][0]
    assert "tham số" in tool["content"]  # tool still got the bad-args error, not an empty-args run
    assert msg.reply.call_args[0][0] == "xong"


def test_eval_stub_query_data_is_realistic_and_guarded():
    import json
    from core.data_catalog import DATASETS
    from scripts import eval_tools as ev
    assert "voice_stats" in ev.stub_result("describe_data", "{}")
    for d in DATASETS:
        for _q, sql in d.examples:
            out = ev.stub_result("query_data", json.dumps({"sql": sql}))
            assert not out.startswith("Lỗi") and "không có dòng" not in out, (d.name, out)
    assert ev.stub_result("query_data", '{"sql": "SELECT * FROM chat_history"}').startswith("Lỗi")
    assert "không có dòng" in ev.stub_result("query_data", '{"sql": "SELECT * FROM voice_stats WHERE hours > 999"}')

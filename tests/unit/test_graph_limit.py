"""Per-message Gemini call limit (001 D15): 8 calls, then a fixed answer."""

from __future__ import annotations

from app.agent.graph import LIMIT_MESSAGE
from evals.fake_llm import ScriptedLLM, call, say
from evals.fake_shop import make_token
from tests.helpers import chat, running_app


async def test_model_looping_on_tools_stops_after_eight_calls(tmp_path):
    # Given a model that never stops calling a tool
    llm = ScriptedLLM([call("list_orders", call_id=f"c{i}") for i in range(12)])
    async with running_app(tmp_path, llm) as (client, _):
        # When
        _, events = await chat(client, make_token(1), "주문 보여 주세요")
    # Then the eighth call was the last and the customer gets the limit answer
    assert len(llm.requests) == 8
    assert ("message", LIMIT_MESSAGE) in [(n, d.get("text")) for n, d in events]


async def test_answer_on_the_eighth_call_is_delivered(tmp_path):
    llm = ScriptedLLM([*[call("list_orders", call_id=f"c{i}") for i in range(7)], say("주문은 4건입니다.")])
    async with running_app(tmp_path, llm) as (client, _):
        _, events = await chat(client, make_token(1), "주문 보여 주세요")
    assert len(llm.requests) == 8
    assert [d["text"] for n, d in events if n == "message"] == ["주문은 4건입니다."]


async def test_limit_resets_for_the_next_customer_message(tmp_path):
    llm = ScriptedLLM([*[call("list_orders", call_id=f"a{i}") for i in range(8)], *[call("list_orders", call_id=f"b{i}") for i in range(7)], say("두 번째 답")])
    async with running_app(tmp_path, llm) as (client, _):
        token = make_token(1)
        _, first = await chat(client, token, "첫 질문")
        _, second = await chat(client, token, "둘째 질문", first[-1][1]["thread_id"])
    assert [d["text"] for n, d in second if n == "message"] == ["두 번째 답"]

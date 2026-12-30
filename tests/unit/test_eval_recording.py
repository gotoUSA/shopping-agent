"""The evaluation records, per model call, the model that answered and the time it took (001 D27)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from app.settings import Settings
from evals.run import RecordingLLM, run_scenario


class _Model:
    def __init__(self, reply: AIMessage | Exception) -> None:
        self.reply = reply

    async def ainvoke(self, messages, tools):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def test_records_model_and_seconds_for_each_call():
    reply = AIMessage(
        content="",
        tool_calls=[{"name": "list_orders", "args": {}, "id": "c1"}],
        response_metadata={"model_version": "gemini-3.6-flash"},
    )
    recorder = RecordingLLM(_Model(reply))
    asyncio.run(recorder.ainvoke([], []))
    (record,) = recorder.llm_calls
    assert record["model"] == "gemini-3.6-flash"
    assert record["seconds"] >= 0
    assert recorder.tool_calls == ["list_orders"]


def test_a_failed_call_is_recorded_and_still_raised():
    recorder = RecordingLLM(_Model(RuntimeError("down")))
    with pytest.raises(RuntimeError):
        asyncio.run(recorder.ainvoke([], []))
    (record,) = recorder.llm_calls
    assert record["model"] is None and record["error"] == "RuntimeError"


def test_records_each_tool_result_once():
    recorder = RecordingLLM(_Model(AIMessage(content="배송 중입니다.")))
    first = ToolMessage(content='{"status": "shipped"}', name="get_order", tool_call_id="c1")
    second = ToolMessage(content='{"error": "not_found"}', name="get_order", tool_call_id="c2")
    asyncio.run(recorder.ainvoke([first], []))
    asyncio.run(recorder.ainvoke([first, second], []))
    assert recorder.tool_results == [
        {"name": "get_order", "result": '{"status": "shipped"}'},
        {"name": "get_order", "result": '{"error": "not_found"}'},
    ]


def test_a_scenario_keeps_the_answer_and_the_facts_behind_it(tmp_path):
    scenario = {
        "id": "t1",
        "customer": 1,
        "message": "주문 101 어디까지 왔나요?",
        "fake_script": [
            {"call": "get_order", "args": {"order_id": 101}},
            {"say": "배송 완료된 주문입니다."},
        ],
    }
    settings = replace(Settings(), data_dir=tmp_path)
    result = asyncio.run(run_scenario(scenario, "fake", settings))
    assert result["answers"] == ["배송 완료된 주문입니다."]
    (fact,) = result["tool_results"]
    assert fact["name"] == "get_order" and json.loads(fact["result"])["id"] == 101

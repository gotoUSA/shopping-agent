"""The evaluation records, per model call, the model that answered and the time it took (001 D27)."""

from __future__ import annotations

import asyncio

import pytest
from langchain_core.messages import AIMessage

from evals.run import RecordingLLM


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

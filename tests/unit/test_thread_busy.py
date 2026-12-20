"""One turn at a time per thread (001 D21): a thread waiting on Gemini answers 409."""

from __future__ import annotations

from app.agent.llm import LLMUnavailable
from evals.fake_llm import ScriptedLLM, say
from evals.fake_shop import make_token
from tests.helpers import chat, running_app


async def test_new_message_while_request_waits_on_gemini_gets_409(tmp_path):
    llm = ScriptedLLM([LLMUnavailable("down"), say("다른 대화 답")])
    token = make_token(1)
    async with running_app(tmp_path, llm, retry_schedule_seconds=(600.0,)) as (client, _):
        _, events = await chat(client, token, "주문 보여 주세요")
        thread_id = events[-1][1]["thread_id"]
        busy, _ = await chat(client, token, "아직이에요?", thread_id)
        # Another thread of the same customer is not blocked
        other, other_events = await chat(client, token, "새 질문")
    assert busy.status_code == 409
    assert other.status_code == 200
    assert [d["text"] for n, d in other_events if n == "message"] == ["다른 대화 답"]

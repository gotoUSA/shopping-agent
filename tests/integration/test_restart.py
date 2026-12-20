"""After a restart the conversation is still there and the model keeps its
context; requests that were waiting on Gemini turn into failure notices (001 D3, D6)."""

from __future__ import annotations

from app.agent.llm import LLMUnavailable
from app.retry_worker import FAILED_TEXT
from evals.fake_llm import ScriptedLLM, say
from evals.fake_shop import make_token
from tests.helpers import auth, chat, running_app


async def test_conversation_survives_restart_and_model_sees_it(tmp_path):
    token = make_token(1)
    async with running_app(tmp_path, ScriptedLLM([say("주문 101은 배송완료입니다.")])) as (client, _):
        _, events = await chat(client, token, "101 어디쯤이에요?")
        thread_id = events[-1][1]["thread_id"]
    # Restart: a new app on the same data folder
    second_llm = ScriptedLLM([say("네, 101 말씀이시죠.")])
    async with running_app(tmp_path, second_llm) as (client, _):
        stored = (await client.get(f"/threads/{thread_id}/messages", headers=auth(token))).json()
        await chat(client, token, "그거 언제 왔죠?", thread_id)
    assert [(m["role"], m["content"]) for m in stored["messages"]] == [
        ("customer", "101 어디쯤이에요?"),
        ("assistant", "주문 101은 배송완료입니다."),
    ]
    # The model's input after the restart carries the earlier turns
    (request,) = second_llm.requests
    assert "101 어디쯤이에요?" in request and "주문 101은 배송완료입니다." in request


async def test_waiting_request_becomes_failure_notice_after_restart(tmp_path):
    token = make_token(1)
    llm = ScriptedLLM([LLMUnavailable("down")])
    async with running_app(tmp_path, llm, retry_schedule_seconds=(600.0,)) as (client, _):
        _, events = await chat(client, token, "주문 보여 주세요")
        thread_id = events[-1][1]["thread_id"]
        assert "delayed" in [n for n, _ in events]
    async with running_app(tmp_path, ScriptedLLM()) as (client, _):
        data = (await client.get(f"/threads/{thread_id}/messages", headers=auth(token))).json()
        # The thread is free again for a new message
        r, _ = await chat(client, token, "다시 보낼게요", thread_id)
    assert data["waiting"] is False
    assert data["messages"][-1]["kind"] == "failed"
    assert data["messages"][-1]["content"] == FAILED_TEXT
    assert r.status_code == 200

"""The chat API's contract and the confirmation record (001 D19, D22).

- D22: a message without ``thread_id`` starts a thread owned by the customer,
  every event carries ``thread_id``, and a turn runs apart from the request, so
  an answer nobody read from the stream is still in the thread's messages.
- D19: the tool reruns on resume, but one tool call has one confirmation.
"""

from __future__ import annotations

import asyncio
import json

from app.agent.tools import PROPOSE_RETURN
from evals.fake_llm import ScriptedLLM, call, say
from evals.fake_shop import FakeShop, make_token
from tests.helpers import auth, chat, running_app

PROPOSE = {
    "order_id": 101,
    "items": [{"order_item_id": 1001, "quantity": 1}],
    "reason": "defective",
}
ACCOUNT = {
    "refund_account_bank": "부산은행",
    "refund_account_number": "110987654321",
    "refund_account_holder": "고객",
}


async def test_message_without_thread_id_starts_a_thread_and_every_event_names_it(
    tmp_path,
):
    token = make_token(1)
    async with running_app(
        tmp_path, ScriptedLLM([call("list_orders"), say("주문 3건입니다.")])
    ) as (client, _):
        r, events = await chat(client, token, "주문 보여 주세요")
        thread_ids = {d.get("thread_id") for _, d in events}
        (thread_id,) = thread_ids
        owner_reads = await client.get(
            f"/threads/{thread_id}/messages", headers=auth(token)
        )
        other_reads = await client.get(
            f"/threads/{thread_id}/messages", headers=auth(make_token(2))
        )
    assert r.status_code == 200
    assert [n for n, _ in events] == ["step", "message", "done"]
    assert thread_id
    assert owner_reads.status_code == 200 and other_reads.status_code == 404


class HeldLLM:
    """Answers only after ``gate`` is set, so the customer can leave first."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.gate = asyncio.Event()
        self.called = asyncio.Event()

    async def ainvoke(self, messages, tools):
        self.called.set()
        await self.gate.wait()
        return say(self.text)


async def test_answer_is_saved_when_customer_drops_the_stream(tmp_path):
    # Given a /chat request whose answer is still being made
    token = make_token(1)
    llm = HeldLLM("배송 중입니다.")
    async with running_app(tmp_path, llm) as (client, app):
        thread_id = await app.state.service.store.create_thread(1)
        body = json.dumps({"message": "101 어디쯤이에요?", "thread_id": thread_id}).encode()
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/chat",
            "raw_path": b"/chat",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"agent.test"),
                (b"content-type", b"application/json"),
                (b"authorization", f"Bearer {token}".encode()),
            ],
            "client": ("test", 1),
            "server": ("agent.test", 80),
        }
        left = asyncio.Event()
        sent: list[dict] = []
        body_sent = False

        async def receive() -> dict:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await left.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            sent.append(message)

        request = asyncio.create_task(app(scope, receive, send))
        await asyncio.wait_for(llm.called.wait(), 5)
        # When the customer closes the connection before the answer
        left.set()
        await asyncio.wait_for(request, 5)
        llm.gate.set()
        for _ in range(100):
            data = (await client.get(f"/threads/{thread_id}/messages", headers=auth(token))).json()
            if any(m["role"] == "assistant" for m in data["messages"]):
                break
            await asyncio.sleep(0.02)
    # Then the response had started, and the answer is in the thread anyway
    assert sent and sent[0]["type"] == "http.response.start" and sent[0]["status"] == 200
    assert [m["content"] for m in data["messages"] if m["role"] == "assistant"] == ["배송 중입니다."]


async def test_resumed_proposal_keeps_its_one_confirmation(tmp_path):
    shop = FakeShop.with_two_customers()
    token = make_token(1)
    async with running_app(
        tmp_path, ScriptedLLM([call(PROPOSE_RETURN, PROPOSE)]), shop=shop
    ) as (client, app):
        _, events = await chat(client, token, "101 반품")
        proposal = next(d for n, d in events if n == "confirm_required")
        body = {
            "confirmation_id": proposal["confirmation_id"],
            "decision": "confirm",
            **ACCOUNT,
        }
        # The confirmation resumes the graph, which reruns propose_return from the top
        reply = (
            await client.post(
                f"/threads/{proposal['thread_id']}/confirmations",
                json=body,
                headers=auth(token),
            )
        ).json()
        async with app.state.service.store._db.execute(
            "SELECT confirmation_id FROM confirmations WHERE thread_id = ?",
            (proposal["thread_id"],),
        ) as cur:
            rows = [r["confirmation_id"] for r in await cur.fetchall()]
        messages = (
            await client.get(
                f"/threads/{proposal['thread_id']}/messages", headers=auth(token)
            )
        ).json()["messages"]
    assert reply["kind"] == "done"
    assert rows == [proposal["confirmation_id"]]
    # The rerun reached the same interrupt, so the answer is the submission's
    # result, not a fresh returnability check that now finds the new return
    assert messages[-1]["content"] == reply["message"]
    assert shop.creates() == 1

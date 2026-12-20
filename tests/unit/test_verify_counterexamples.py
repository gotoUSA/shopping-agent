"""Counterexamples found by the 001 ``/verify`` refuter (2026-12-20), kept as regression tests.

Each test failed on the code before its fix. Runs on the fake shop and a scripted
model (``process.md`` 4): the shop's answer to one item listed twice is the
measured one (``probes/results/shop_duplicate_item_return_run1.json``).
"""

from __future__ import annotations

import asyncio
import json

import httpx

from langchain_core.messages import AIMessage

from app.agent.graph import HELD_BACK_NOTE, LIMIT_MESSAGE
from app.agent.tools import PROPOSE_RETURN
from app.agent.llm import LLMUnavailable
from app.retry_worker import FAILED_TEXT
from app.returns.submit import ReturnSubmitter
from app.service import ERROR_TEXT
from app.shop_client import ShopClient
from app.store import Store
from evals.fake_llm import ScriptedLLM, call, last_tool_json, say
from evals.fake_shop import FakeShop, make_token
from tests.helpers import auth, chat, running_app, wait_until_answered

ACCOUNT = {
    "refund_account_bank": "부산은행",
    "refund_account_number": "110987654321",
    "refund_account_holder": "고객",
}


# --- one item listed twice in one proposal (refuter #14a) ---------------------


async def _propose(
    tmp_path, shop: FakeShop, items: list[dict]
) -> tuple[list[tuple[str, dict]], dict | None]:
    args = {"order_id": 0, "items": items, "reason": "change_of_mind"}
    args["order_id"] = 101 if items[0]["order_item_id"] == 1001 else 104
    llm = ScriptedLLM(
        [
            call(PROPOSE_RETURN, args),
            lambda m: say(json.dumps(last_tool_json(m), ensure_ascii=False)),
        ]
    )
    async with running_app(tmp_path, llm, shop=shop) as (client, _):
        _, events = await chat(client, make_token(1), "반품")
    answer = next((d["text"] for n, d in events if n == "message"), None)
    return events, json.loads(answer) if answer else None


async def test_item_listed_twice_above_ordered_quantity_gets_reason(tmp_path):
    # Order 101's earphone was ordered once; two lines of one each make two
    shop = FakeShop.with_two_customers()
    events, result = await _propose(
        tmp_path,
        shop,
        [
            {"order_item_id": 1001, "quantity": 1},
            {"order_item_id": 1001, "quantity": 1},
        ],
    )
    assert "confirm_required" not in [n for n, _ in events]
    assert result is not None and result["error"] == "not_returnable"


async def test_item_listed_twice_within_ordered_quantity_is_one_line(tmp_path):
    # Order 104's film was ordered twice: the proposal shows one line of two,
    # because the shop answers 500 to a return that lists one item twice
    shop = FakeShop.with_two_customers()
    shop.orders[104]["status"] = "delivered"
    events, _ = await _propose(
        tmp_path,
        shop,
        [
            {"order_item_id": 1005, "quantity": 1},
            {"order_item_id": 1005, "quantity": 1},
        ],
    )
    proposal = next(d for n, d in events if n == "confirm_required")
    assert [
        (i["order_item_id"], i["quantity"]) for i in proposal["proposal"]["items"]
    ] == [(1005, 2)]


# --- a 401 after an uncertain send (refuter #2a, #3) --------------------------


class SequenceTransport(httpx.AsyncBaseTransport):
    """Records "METHOD path status"; the token expires just before the second POST."""

    def __init__(self, shop: FakeShop, token: str) -> None:
        self.shop = shop
        self.inner = shop.transport()
        self.token = token
        self.calls: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and sum(c.startswith("POST") for c in self.calls) == 1:
            self.shop.revoked.add(self.token)
        status = "timeout"
        try:
            response = await self.inner.handle_async_request(request)
            status = str(response.status_code)
            return response
        finally:
            self.calls.append(f"{request.method} {request.url.path} {status}")


async def test_resend_after_a_401_still_looks_up_first(tmp_path):
    # Given the first POST timed out (nothing created), the lookup found nothing,
    # and the resend got 401 because the token expired in between
    shop = FakeShop.with_two_customers()
    shop.create_failures = ["timeout"]
    old = make_token(1)
    transport = SequenceTransport(shop, old)
    store = await Store.open(tmp_path / "agent.sqlite3")
    try:
        proposal = {
            "order_id": 101,
            "items": [{"order_item_id": 1001, "product_name": "이어폰", "quantity": 1}],
            "reason": "change_of_mind",
            "reason_display": "단순변심",
            "reason_detail": "",
        }
        confirmation = await store.get_or_create_confirmation(
            "t", 1, "call", 101, proposal
        )
        submitter = ReturnSubmitter(
            store, ShopClient("http://shop.test", 0.3, transport=transport), 0.3
        )
        first = await submitter.submit(confirmation, ACCOUNT, old, 1)
        # When the customer logs in again and sends the same confirmation
        fresh = make_token(1)
        second = await submitter.submit(confirmation, ACCOUNT, fresh, 1)
    finally:
        await store.close()
    assert first.kind == "auth"
    assert second.kind == "done"
    # Then the POST after the 401 came only after another lookup of open returns
    posts = [i for i, c in enumerate(transport.calls) if c.startswith("POST")]
    assert len(posts) == 3 and transport.calls[posts[1]].endswith("401")
    between = transport.calls[posts[1] + 1 : posts[2]]
    assert any(c.startswith("GET /api/returns/ ") for c in between), transport.calls
    assert len(shop.returns_of(1)) == 2  # the seeded one and this one


# --- a reply with no text and no tool call (refuter #9) -----------------------


async def test_empty_reply_tells_the_customer_instead_of_saying_nothing(tmp_path):
    token = make_token(1)
    async with running_app(tmp_path, ScriptedLLM([say("")])) as (client, _):
        _, events = await chat(client, token, "주문 보여 주세요")
        thread_id = events[-1][1]["thread_id"]
        messages = (
            await client.get(f"/threads/{thread_id}/messages", headers=auth(token))
        ).json()["messages"]
    assert ("error", ERROR_TEXT) in [(n, d.get("text")) for n, d in events]
    assert [m["content"] for m in messages if m["role"] == "assistant"] == [ERROR_TEXT]


async def test_empty_reply_on_a_retry_saves_the_failure_notice(tmp_path):
    token = make_token(1)
    llm = ScriptedLLM([LLMUnavailable("down"), say("")])
    async with running_app(tmp_path, llm, retry_schedule_seconds=(0.02,) * 5) as (
        client,
        _,
    ):
        _, events = await chat(client, token, "주문 보여 주세요")
        thread_id = events[-1][1]["thread_id"]
        data = await wait_until_answered(client, token, thread_id)
    assert not data["waiting"]
    assert data["messages"][-1]["content"] == FAILED_TEXT


# --- a turn cut off by a stop or a kill (refuter #10) -------------------------


async def test_message_left_unanswered_by_the_last_process_gets_a_notice(tmp_path):
    # Given the last process stored a customer message and stopped before any
    # answer or waiting row (a kill, or a stop while Gemini was being called)
    store = await Store.open(tmp_path / "agent.sqlite3")
    thread_id = await store.create_thread(1)
    await store.add_message(thread_id, "customer", "text", "주문 보여 주세요")
    answered = await store.create_thread(1)
    await store.add_message(answered, "customer", "text", "안녕하세요")
    await store.add_message(answered, "assistant", "text", "네")
    await store.close()
    # When the server starts again
    async with running_app(tmp_path, ScriptedLLM([])) as (client, _):
        left = (
            await client.get(
                f"/threads/{thread_id}/messages", headers=auth(make_token(1))
            )
        ).json()["messages"]
        done = (
            await client.get(
                f"/threads/{answered}/messages", headers=auth(make_token(1))
            )
        ).json()["messages"]
    # Then the customer is told, and the answered thread is left alone
    assert left[-1]["content"] == FAILED_TEXT
    assert [m["content"] for m in done] == ["안녕하세요", "네"]


# --- two messages to one thread at once (refuter #13) -------------------------


class HeldLLM:
    def __init__(self) -> None:
        self.gate = asyncio.Event()

    async def ainvoke(self, messages, tools):
        await self.gate.wait()
        return say("답")


async def test_two_messages_to_one_thread_at_once_one_gets_409(tmp_path):
    token = make_token(1)
    llm = HeldLLM()
    llm.gate.set()
    async with running_app(tmp_path, llm) as (client, _):
        _, events = await chat(client, token, "처음")
        thread_id = events[-1][1]["thread_id"]
        # Both requests arrive while the thread is free; the model is held
        llm.gate.clear()
        a = asyncio.create_task(chat(client, token, "하나", thread_id))
        b = asyncio.create_task(chat(client, token, "둘", thread_id))
        await asyncio.sleep(0.2)
        llm.gate.set()
        (first, _), (second, _) = await asyncio.gather(a, b)
    assert sorted([first.status_code, second.status_code]) == [200, 409]


# --- decisions made after the /verify report (001 D31, D32, D33) --------------


class CountingLLM(ScriptedLLM):
    def __init__(self, steps) -> None:
        super().__init__(steps)
        self.calls = 0

    async def ainvoke(self, messages, tools):
        self.calls += 1
        return await super().ainvoke(messages, tools)


async def test_failed_calls_and_retries_stay_within_the_limit(tmp_path):
    # Given seven calls that succeed, then Gemini down for the eighth (refuter #11)
    steps = [call("list_orders", call_id=f"c{i}") for i in range(7)] + [LLMUnavailable("down")] * 5 + [say("답")]
    llm = CountingLLM(steps)
    token = make_token(1)
    async with running_app(tmp_path, llm, retry_schedule_seconds=(0.02,) * 5) as (client, _):
        _, events = await chat(client, token, "주문")
        data = await wait_until_answered(client, token, events[-1][1]["thread_id"])
    # Then the failed call counts, the retry meets the limit, and the customer is told
    assert "delayed" in [n for n, _ in events]
    assert llm.calls == 8
    assert data["messages"][-1]["content"] == LIMIT_MESSAGE


async def test_second_proposal_in_one_reply_waits_its_turn(tmp_path):
    # Given one reply proposing returns on two orders (refuter #19a)
    shop = FakeShop.with_two_customers()
    shop.orders[104]["status"] = "delivered"
    two = AIMessage(
        content="",
        tool_calls=[
            {"name": PROPOSE_RETURN, "args": {"order_id": 101, "items": [{"order_item_id": 1001, "quantity": 1}], "reason": "defective"}, "id": "pA", "type": "tool_call"},
            {"name": PROPOSE_RETURN, "args": {"order_id": 104, "items": [{"order_item_id": 1005, "quantity": 1}], "reason": "defective"}, "id": "pB", "type": "tool_call"},
        ],
    )
    token = make_token(1)
    async with running_app(tmp_path, ScriptedLLM([two]), shop=shop) as (client, _):
        _, events = await chat(client, token, "101 이어폰이랑 104 필름 반품")
        (proposal,) = [d for n, d in events if n == "confirm_required"]
        body = {"confirmation_id": proposal["confirmation_id"], "decision": "confirm", **ACCOUNT}
        reply = (await client.post(f"/threads/{proposal['thread_id']}/confirmations", json=body, headers=auth(token))).json()
        messages = (await client.get(f"/threads/{proposal['thread_id']}/messages", headers=auth(token))).json()["messages"]
    # Then the first is confirmed and told in the thread, the second is not shown
    assert proposal["proposal"]["order_id"] == 101 and reply["kind"] == "done"
    assert [m["kind"] for m in messages if m["role"] == "assistant"] == ["confirm_required", "text"]
    assert messages[-1]["content"] == f"{reply['message']} {HELD_BACK_NOTE}"
    assert shop.creates() == 1


async def test_new_message_while_a_proposal_waits_gets_409(tmp_path):
    # Given a confirmation screen the customer has not answered (refuter #19b)
    llm = ScriptedLLM([call(PROPOSE_RETURN, {"order_id": 101, "items": [{"order_item_id": 1001, "quantity": 1}], "reason": "defective"}), say("102는 배송 중입니다.")])
    token = make_token(1)
    async with running_app(tmp_path, llm) as (client, _):
        _, events = await chat(client, token, "101 반품")
        proposal = next(d for n, d in events if n == "confirm_required")
        blocked, _ = await chat(client, token, "102는 어디쯤?", proposal["thread_id"])
        # After the customer cancels, the thread takes messages again
        body = {"confirmation_id": proposal["confirmation_id"], "decision": "cancel"}
        await client.post(f"/threads/{proposal['thread_id']}/confirmations", json=body, headers=auth(token))
        after, after_events = await chat(client, token, "102는 어디쯤?", proposal["thread_id"])
    assert blocked.status_code == 409
    assert after.status_code == 200
    assert [d["text"] for n, d in after_events if n == "message"] == ["102는 배송 중입니다."]

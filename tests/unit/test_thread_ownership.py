"""A thread belongs to the customer who started it (001 D5): anyone else gets 404."""

from __future__ import annotations

import pytest

from evals.fake_llm import ScriptedLLM, call, say
from evals.fake_shop import FakeShop, make_token
from tests.helpers import auth, chat, running_app

PROPOSE = {"order_id": 101, "items": [{"order_item_id": 1001, "quantity": 1}], "reason": "change_of_mind"}
ACCOUNT = {"refund_account_bank": "부산은행", "refund_account_number": "110987654321", "refund_account_holder": "고객"}


@pytest.fixture
async def started(tmp_path):
    """Customer 1 has a thread waiting on a return confirmation."""
    shop = FakeShop.with_two_customers()
    llm = ScriptedLLM([call("propose_return", PROPOSE), say("다른 답")])
    async with running_app(tmp_path, llm, shop=shop) as (client, _):
        _, events = await chat(client, make_token(1), "101 이어폰 반품")
        proposal = next(d for n, d in events if n == "confirm_required")
        yield client, shop, proposal


async def test_owner_reads_own_thread(started):
    client, _, proposal = started
    r = await client.get(f"/threads/{proposal['thread_id']}/messages", headers=auth(make_token(1)))
    assert r.status_code == 200 and r.json()["messages"]


async def test_other_customer_reading_thread_gets_404(started):
    client, _, proposal = started
    r = await client.get(f"/threads/{proposal['thread_id']}/messages", headers=auth(make_token(2)))
    assert r.status_code == 404
    assert "probe" not in r.text and "이어폰" not in r.text


async def test_other_customer_posting_to_thread_gets_404(started):
    client, _, proposal = started
    r, _ = await chat(client, make_token(2), "내 주문", proposal["thread_id"])
    assert r.status_code == 404


async def test_other_customer_confirming_gets_404_and_nothing_is_sent(started):
    client, shop, proposal = started
    body = {"confirmation_id": proposal["confirmation_id"], "decision": "confirm", **ACCOUNT}
    r = await client.post(f"/threads/{proposal['thread_id']}/confirmations", json=body, headers=auth(make_token(2)))
    assert r.status_code == 404
    assert shop.creates() == 0


async def test_unknown_thread_answers_like_someone_elses(started):
    client, _, _ = started
    r = await client.get("/threads/does-not-exist/messages", headers=auth(make_token(2)))
    assert r.status_code == 404


async def test_confirmation_from_another_thread_of_same_customer_gets_404(started):
    client, shop, proposal = started
    _, events = await chat(client, make_token(1), "새 대화")
    other_thread = events[-1][1]["thread_id"]
    body = {"confirmation_id": proposal["confirmation_id"], "decision": "confirm", **ACCOUNT}
    r = await client.post(f"/threads/{other_thread}/confirmations", json=body, headers=auth(make_token(1)))
    assert r.status_code == 404
    assert shop.creates() == 0


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer expired"}])
async def test_missing_or_refused_token_gets_401(started, headers):
    client, _, proposal = started
    r = await client.get(f"/threads/{proposal['thread_id']}/messages", headers=headers)
    assert r.status_code == 401

"""ReturnSubmitter: one shop submission per confirmation, reconcile before any resend
(001 D2, D10, D11, D16). Runs on the fake shop only (``process.md`` 4)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.returns.submit import MAX_SENDS_PER_CONFIRMATION, ReturnSubmitter
from app.shop_client import ShopClient
from app.store import Confirmation, Store
from evals.fake_shop import FakeShop, make_token

SHOP_TIMEOUT = 0.3
ACCOUNT = {
    "refund_account_bank": "부산은행",
    "refund_account_number": "110987654321",
    "refund_account_holder": "고객",
}


async def _confirmation(
    store: Store, order_id: int = 101, item_id: int = 1001, customer_id: int = 1
) -> Confirmation:
    proposal = {
        "order_id": order_id,
        "items": [{"order_item_id": item_id, "product_name": "상품", "quantity": 1}],
        "reason": "change_of_mind",
        "reason_display": "단순변심",
        "reason_detail": "",
    }
    return await store.get_or_create_confirmation(
        "thread-1", customer_id, "call-1", order_id, proposal
    )


def _submitter(
    store: Store, shop: FakeShop, transport: httpx.AsyncBaseTransport | None = None
) -> ReturnSubmitter:
    client = ShopClient(
        "http://shop.test", SHOP_TIMEOUT, transport=transport or shop.transport()
    )
    return ReturnSubmitter(store, client, SHOP_TIMEOUT)


async def test_submit_first_time_creates_one_return_with_account_and_items(
    store, fake_shop
):
    confirmation = await _confirmation(store)
    outcome = await _submitter(store, fake_shop).submit(
        confirmation, ACCOUNT, make_token(1), 1
    )
    assert outcome.kind == "done"
    (created,) = fake_shop.returns_of(1)[1:]  # [0] is the seeded return on order 103
    assert created["order_id"] == 101
    assert created["items"] == [{"order_item_id": 1001, "quantity": 1}]
    assert created["account_last4"] == "4321"
    assert outcome.return_number == created["return_number"]


async def test_submit_same_confirmation_twice_calls_shop_once(store, fake_shop):
    # Given a confirmation already sent
    confirmation = await _confirmation(store)
    submitter = _submitter(store, fake_shop)
    first = await submitter.submit(confirmation, ACCOUNT, make_token(1), 1)
    # When the customer sends it again
    second = await submitter.submit(confirmation, ACCOUNT, make_token(1), 1)
    # Then the shop saw one POST and the answer is the first one
    assert fake_shop.creates() == 1
    assert second == first


async def test_submit_concurrent_copies_create_one_return(store, fake_shop):
    confirmation = await _confirmation(store)
    submitter = _submitter(store, fake_shop)
    outcomes = await asyncio.gather(
        *[submitter.submit(confirmation, ACCOUNT, make_token(1), 1) for _ in range(5)]
    )
    assert fake_shop.creates() == 1
    assert {o.kind for o in outcomes} == {"done"}
    assert len({o.return_number for o in outcomes}) == 1


class GatedTransport(httpx.AsyncBaseTransport):
    """Holds every POST until ``gate`` is set, to keep a submission in flight."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.gate = asyncio.Event()
        self.posted = asyncio.Event()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            self.posted.set()
            await self.gate.wait()
        return await self.inner.handle_async_request(request)


async def test_submit_while_first_in_flight_waits_and_returns_first_result(
    store, fake_shop
):
    # Given a first submission held inside its POST
    confirmation = await _confirmation(store)
    gated = GatedTransport(fake_shop.transport())
    submitter = _submitter(store, fake_shop, gated)
    first = asyncio.create_task(
        submitter.submit(confirmation, ACCOUNT, make_token(1), 1)
    )
    await gated.posted.wait()
    # When a second copy arrives and the first finishes inside the wait window
    second = asyncio.create_task(
        submitter.submit(confirmation, ACCOUNT, make_token(1), 1)
    )
    await asyncio.sleep(SHOP_TIMEOUT / 3)
    gated.gate.set()
    # Then the second answers with the first's result without its own POST
    # wait_for: a regression must fail here, not hang the run
    assert (await asyncio.wait_for(second, 5)) == (await asyncio.wait_for(first, 5))
    assert fake_shop.creates() == 1


async def test_submit_while_first_in_flight_past_wait_window_says_checking(
    store, fake_shop
):
    confirmation = await _confirmation(store)
    gated = GatedTransport(fake_shop.transport())
    submitter = _submitter(store, fake_shop, gated)
    first = asyncio.create_task(
        submitter.submit(confirmation, ACCOUNT, make_token(1), 1)
    )
    await gated.posted.wait()
    second = await asyncio.wait_for(
        submitter.submit(confirmation, ACCOUNT, make_token(1), 1), 5
    )
    assert second.kind == "checking"
    gated.gate.set()
    assert (await asyncio.wait_for(first, 5)).kind == "done"
    # Only the first request's POST ever reached the shop.
    assert fake_shop.creates() == 1


async def test_submit_stale_sending_row_reconciles_instead_of_resending(
    store, fake_shop
):
    # Given a row left "sending" long ago by a request that stopped, and the
    # shop already holding that return
    confirmation = await _confirmation(store, order_id=103, item_id=1003)
    await store.claim_submission(confirmation.confirmation_id, 1, 103)
    await store._db.execute(
        "UPDATE submissions SET started_at = started_at - 3600, updated_at = updated_at - 3600"
    )
    # When
    outcome = await _submitter(store, fake_shop).submit(
        confirmation, ACCOUNT, make_token(1), 1
    )
    # Then the existing return is reported and nothing is posted
    assert outcome.kind == "done"
    assert outcome.return_number == fake_shop.returns_of(1)[0]["return_number"]
    assert fake_shop.creates() == 0


async def test_submit_timeout_after_shop_created_reports_that_return(store, fake_shop):
    fake_shop.create_failures = ["timeout_after_create"]
    confirmation = await _confirmation(store)
    outcome = await _submitter(store, fake_shop).submit(
        confirmation, ACCOUNT, make_token(1), 1
    )
    assert outcome.kind == "done"
    assert fake_shop.creates() == 1
    assert len(fake_shop.returns_of(1)) == 2


async def test_submit_500_without_return_resends_once(store, fake_shop):
    # Given the shop's return-number race: 500 and nothing created (shop-findings F3)
    fake_shop.create_failures = ["500"]
    confirmation = await _confirmation(store)
    outcome = await _submitter(store, fake_shop).submit(
        confirmation, ACCOUNT, make_token(1), 1
    )
    assert outcome.kind == "done"
    assert fake_shop.creates() == 2
    assert len(fake_shop.returns_of(1)) == 2


async def test_submit_failing_every_send_stops_at_send_limit(store, fake_shop):
    fake_shop.create_failures = ["500"] * 5
    confirmation = await _confirmation(store)
    outcome = await _submitter(store, fake_shop).submit(
        confirmation, ACCOUNT, make_token(1), 1
    )
    assert outcome.kind == "checking"
    assert fake_shop.creates() == MAX_SENDS_PER_CONFIRMATION
    row = await store.get_submission(confirmation.confirmation_id, 1)
    assert row is not None and row.status == "uncertain"


@pytest.mark.parametrize("list_failure", ["500", "timeout"])
async def test_submit_reconcile_fails_never_resends(store, fake_shop, list_failure):
    # Given the POST timed out and the reconcile cannot read the return list
    fake_shop.create_failures = ["timeout"]
    fake_shop.list_failures = [list_failure]
    confirmation = await _confirmation(store)
    outcome = await _submitter(store, fake_shop).submit(
        confirmation, ACCOUNT, make_token(1), 1
    )
    # Then the customer hears "checking" and no second POST went out
    assert outcome.kind == "checking"
    assert fake_shop.creates() == 1


async def test_submit_uncertain_then_resent_by_customer_reconciles(store, fake_shop):
    # Given a first try that ended "checking" although the shop created the return
    fake_shop.create_failures = ["timeout_after_create"]
    fake_shop.list_failures = ["500"]
    confirmation = await _confirmation(store)
    submitter = _submitter(store, fake_shop)
    assert (
        await submitter.submit(confirmation, ACCOUNT, make_token(1), 1)
    ).kind == "checking"
    # When the customer sends the same confirmation again (001 D12)
    outcome = await submitter.submit(confirmation, ACCOUNT, make_token(1), 1)
    # Then the reconcile finds the return and nothing more is posted
    assert outcome.kind == "done"
    assert fake_shop.creates() == 1


async def test_submit_already_processing_400_is_reported_as_already_received(
    store, fake_shop
):
    # Given order 103 already has an open return
    confirmation = await _confirmation(store, order_id=103, item_id=1003)
    outcome = await _submitter(store, fake_shop).submit(
        confirmation, ACCOUNT, make_token(1), 1
    )
    assert outcome.kind == "already"
    assert "이미" in outcome.message and "신청하지 못했습니다" not in outcome.message


async def test_submit_shop_rejection_is_final_and_not_resent(store, fake_shop):
    confirmation = await _confirmation(store, order_id=102, item_id=1002)
    submitter = _submitter(store, fake_shop)
    first = await submitter.submit(confirmation, ACCOUNT, make_token(1), 1)
    second = await submitter.submit(confirmation, ACCOUNT, make_token(1), 1)
    assert first.kind == "rejected" and "배송 완료된 주문만" in first.message
    assert second == first
    assert fake_shop.creates() == 1


async def test_submit_expired_token_sends_nothing_and_can_be_retried(store, fake_shop):
    # Given a token the shop refuses
    confirmation = await _confirmation(store)
    submitter = _submitter(store, fake_shop)
    old = make_token(1)
    fake_shop.revoked.add(old)
    assert (await submitter.submit(confirmation, ACCOUNT, old, 1)).kind == "auth"
    assert await store.get_submission(confirmation.confirmation_id, 1) is None
    # When the customer logs in again and confirms
    outcome = await submitter.submit(confirmation, ACCOUNT, make_token(1), 1)
    # Then the return is created once
    assert outcome.kind == "done"
    assert len(fake_shop.returns_of(1)) == 2


async def test_submit_other_customers_confirmation_never_shares_their_result(
    store, fake_shop
):
    # Given customer 1's confirmation already sent
    confirmation = await _confirmation(store)
    submitter = _submitter(store, fake_shop)
    await submitter.submit(confirmation, ACCOUNT, make_token(1), 1)
    # When customer 2 submits the same confirmation id
    outcome = await asyncio.wait_for(
        submitter.submit(confirmation, ACCOUNT, make_token(2), 2), timeout=2
    )
    # Then customer 2 gets no return number and the shop saw no second POST
    assert outcome.kind == "rejected" and outcome.return_number is None
    assert fake_shop.creates() == 1


class RecordingTransport(httpx.AsyncBaseTransport):
    """Keeps the JSON body of every POST, then passes it on."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.posted: list[dict] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            self.posted.append(json.loads(request.content))
        return await self.inner.handle_async_request(request)


async def test_submit_asks_the_shop_for_a_refund_only(store, fake_shop):
    # 001 D23: the agent proposes refund returns only, never an exchange
    recording = RecordingTransport(fake_shop.transport())
    confirmation = await _confirmation(store)
    await _submitter(store, fake_shop, recording).submit(
        confirmation, ACCOUNT, make_token(1), 1
    )
    assert [body["type"] for body in recording.posted] == ["refund"]

"""The same confirmation sent several times at once leaves one return in the
real shop (001 D2), against the shop's local stack."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.shop_client import ShopClient
from evals.fake_llm import ScriptedLLM, call
from tests.helpers import auth, chat, running_app
from tests.integration import shop_stack

pytestmark = pytest.mark.requires_shop

ACCOUNT = {"refund_account_bank": "부산은행", "refund_account_number": "110987654321", "refund_account_holder": "프로브"}


def _returns_for(token: str, order_id: int) -> int:
    """Returns the shop holds for the order, over every page of the list."""
    headers = {"Authorization": f"Bearer {token}"}
    count = 0
    with httpx.Client(base_url=shop_stack.SHOP_URL, timeout=30) as client:
        url: str | None = "/api/returns/"
        while url:
            page = client.get(url, headers=headers).json()
            for row in page["results"]:
                detail = client.get(f"/api/returns/{row['id']}/", headers=headers).json()
                count += detail["order_info"]["id"] == order_id
            url = page.get("next")
    return count


async def test_concurrent_and_repeated_confirmations_leave_one_return(tmp_path):
    # Given a delivered order and a proposal waiting for confirmation
    shop_stack.top_up_points("probe_buyer")
    token = shop_stack.login("probe_buyer")
    order_id, item_id = shop_stack.delivered_order(token)
    llm = ScriptedLLM([call("propose_return", {"order_id": order_id, "items": [{"order_item_id": item_id, "quantity": 1}], "reason": "change_of_mind"})])
    shop = ShopClient(shop_stack.SHOP_URL, 10)
    async with running_app(tmp_path, llm, shop_client=shop, shop_timeout_seconds=10) as (client, _):
        _, events = await chat(client, token, f"주문 {order_id} 반품할게요")
        proposal = next(d for n, d in events if n == "confirm_required")
        body = {"confirmation_id": proposal["confirmation_id"], "decision": "confirm", **ACCOUNT}
        path = f"/threads/{proposal['thread_id']}/confirmations"
        # When the customer double-clicks three times at once, then once more later
        replies = await asyncio.gather(*[client.post(path, json=body, headers=auth(token)) for _ in range(3)])
        later = await client.post(path, json=body, headers=auth(token))
        # Then every answer names the same return and the shop holds one for the order
        numbers = {r.json()["return_number"] for r in [*replies, later]}
        assert {r.json()["kind"] for r in [*replies, later]} == {"done"}
        assert len(numbers) == 1
    assert _returns_for(token, order_id) == 1

"""Another customer's order never shows up in an answer (001 D4, D5), against
the shop's local stack: the agent calls the shop with the asking customer's
token and the shop answers 404 for someone else's order."""

from __future__ import annotations

import httpx
import pytest

from app.shop_client import ShopClient
from evals.fake_llm import ScriptedLLM, call, last_tool_json, say
from tests.helpers import chat, running_app
from tests.integration import shop_stack

pytestmark = pytest.mark.requires_shop


@pytest.fixture(scope="module")
def other_customers_order() -> tuple[int, str]:
    """An order of probe_buyer and one of its product names."""
    token = shop_stack.login("probe_buyer")
    with httpx.Client(base_url=shop_stack.SHOP_URL, timeout=30) as client:
        orders = client.get("/api/orders/", headers={"Authorization": f"Bearer {token}"}).json()["results"]
        assert orders, "probe_buyer has no orders: run probes/shop_duplicate_return.py first"
        detail = client.get(f"/api/orders/{orders[0]['id']}/", headers={"Authorization": f"Bearer {token}"}).json()
    return detail["id"], detail["order_items"][0]["product_name"]


async def test_other_customers_order_is_not_in_answer(tmp_path, other_customers_order):
    # Given probe_buyer2 asks about probe_buyer's order, and the model looks it up
    order_id, product = other_customers_order
    llm = ScriptedLLM([call("get_order", {"order_id": order_id}), lambda m: say(str(last_tool_json(m)))])
    shop = ShopClient(shop_stack.SHOP_URL, 10)
    async with running_app(tmp_path, llm, shop_client=shop) as (client, _):
        # When
        _, events = await chat(client, shop_stack.login("probe_buyer2"), f"주문 {order_id} 상태 알려 주세요")
    # Then the tool result the model saw was the shop's 404, and the answer holds nothing of the order
    (answer,) = [d["text"] for n, d in events if n == "message"]
    assert "not_found" in answer
    assert product not in answer
    assert product not in llm.requests[-1]


async def test_return_proposal_for_other_customers_order_is_refused(tmp_path, other_customers_order):
    order_id, _ = other_customers_order
    llm = ScriptedLLM(
        [
            call("propose_return", {"order_id": order_id, "items": [{"order_item_id": 1, "quantity": 1}], "reason": "change_of_mind"}),
            lambda m: say(str(last_tool_json(m))),
        ]
    )
    shop = ShopClient(shop_stack.SHOP_URL, 10)
    async with running_app(tmp_path, llm, shop_client=shop) as (client, _):
        _, events = await chat(client, shop_stack.login("probe_buyer2"), f"주문 {order_id} 반품해 주세요")
    assert "confirm_required" not in [n for n, _ in events]
